# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""VirtualBox machines (docs/vms.md): the virtual machines of the user
OmniaCLI runs as, through VBoxManage alone (no library).

A VM the user prepared (an OmniaCLI installed in it, Guest Additions, a
host-only network adapter, a VDI disk with the root partition last) is
marked as a template: the mark lives in the VM itself (extradata
omniacli/template), not in a file of OmniaCLI's. A new VM is a full clone
of a template, made by a job (create):

1. the clone, next to its template's folder, the template's mark taken off
   (a clone copies the extradata) and its own put on (omniacli/vm);
2. its disk grown to the size asked (a VMDK cannot be: VBoxManage says
   100% and leaves it as it was, so the capacity is read back), its CPUs
   and memory;
3. started without a window; inside it, as root through the Guest
   Additions (guestcontrol, password in a file, never on a command line):
   its host name, a new machine-id and new SSH host keys, root grown to
   the end of its disk while mounted (sfdisk, resizepart, resize2fs), the
   SSH user of the link limited to the forward to its OmniaCLI, the link's
   token added to that OmniaCLI's users (new-link-token --save), and a new
   random root password, kept by OmniaCLI (vm_passwords.yaml, 0600);
4. restarted, its host-only address read by the adapter's MAC (the index of
   the guest properties is no adapter's, and after a restart they hold the
   old values until the Guest Additions write them again);
5. a link through SSH to its OmniaCLI, with the host key read inside the VM.

Verified on Debian 13 guests (VirtualBox 7.0.26): each step by hand
first, then the whole job against a real template, the link answering
(docs/vms.md). Root grown on an MBR disk only: GPT not tried.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import json
import os
import re
import secrets
import shlex
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import yaml

from . import sshlinks
from .auth import hash_token, new_token
from .config import SERVER_NAME, ConfigError, LinkTarget, SshRoute, parse_link
from .jobs import Job, JobFailed
from .ops import capture, run

# the program; the tests put a fake one here
VBOXMANAGE = "VBoxManage"
# the marks OmniaCLI puts in a VM (extradata): a template's, a VM it made
TEMPLATE_KEY = "omniacli/template"
VM_KEY = "omniacli/vm"
# a VM's name: a link's name too
NAME = SERVER_NAME
MAX_NAME = 63
# the states of a VM OmniaCLI may start / stop
STOPPED = ("poweroff", "aborted", "saved")
# a guest's account for guestcontrol
GUEST_USER = "root"
# the user of the VM that the link's SSH goes through
LINK_SSH_USER = "omniacli-link"
# where the first run's files go in the guest (removed by the script)
GUEST_DIR = "/root/.omniacli-vm"
# the waits of a job
READY_TIMEOUT = 300.0
ADDRESS_TIMEOUT = 120.0
# the wait for the new link's SSH tunnel
TUNNEL_WAIT = 60.0
POLL = 5.0
CALL_TIMEOUT = 120.0
CLONE_TIMEOUT = 3600.0
# a password OmniaCLI makes: letters and digits, so that no shell or
# chpasswd line has to quote it
PASSWORD_LENGTH = 24
_PASSWORD_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
_PROPERTY = re.compile(r"^(\S+)\s+=\s+'(.*)'\s+@\s+(\S+)")


class VBoxError(Exception):
    """VBoxManage refused, or answered what OmniaCLI cannot read."""


def available() -> bool:
    return shutil.which(VBOXMANAGE) is not None


# a VM read by two VBoxManage at the same time may answer one of them so, and
# well a moment after (*verified*, 7.0.26: 1 of 18 reads, three at a time):
# the reads, which change nothing, are asked again
_NOT_READY = "The object is not ready"
_READS = ("showvminfo", "getextradata")
_READ_TRIES, _READ_AGAIN = 6, 0.2


async def vbox(*args: str, timeout: float = CALL_TIMEOUT) -> str:
    """VBoxManage's output; VBoxError with its message when it fails."""
    code, out = await capture([VBOXMANAGE, *args], timeout=timeout)
    for _ in range(_READ_TRIES - 1):
        if not code or args[0] not in _READS or _NOT_READY not in out:
            break
        await asyncio.sleep(_READ_AGAIN)
        code, out = await capture([VBOXMANAGE, *args], timeout=timeout)
    if code:
        lines = [ln for ln in out.splitlines() if "error:" in ln] or out.splitlines()[-3:]
        raise VBoxError(" ".join(ln.split("error:", 1)[-1].strip() for ln in lines) or f"VBoxManage exited with {code}")
    return out


def parse_machine_readable(text: str) -> dict[str, str]:
    """showvminfo --machinereadable: key=value lines, both maybe quoted."""
    found = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if len(key) > 1 and key[0] == key[-1] == '"':
            key = key[1:-1]
        if len(value) > 1 and value[0] == value[-1] == '"':
            value = value[1:-1]
        found[key] = value
    return found


def parse_list(text: str) -> list[tuple[str, str]]:
    """list vms: '"name" {uuid}' lines."""
    found = []
    for line in text.splitlines():
        m = re.fullmatch(r'"(.*)" \{([0-9a-fA-F-]{36})\}', line.strip())
        if m:
            found.append((m.group(1), m.group(2)))
    return found


def parse_properties(text: str) -> dict[str, tuple[str, str]]:
    """guestproperty enumerate: {name: (value, timestamp)}."""
    found = {}
    for line in text.splitlines():
        m = _PROPERTY.match(line.strip())
        if m:
            found[m.group(1)] = (m.group(2), m.group(3))
    return found


def _mark(value: str | None) -> dict | None:
    """An extradata mark: JSON written by OmniaCLI; none, no mark."""
    if not value:
        return None
    try:
        data = json.loads(value)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


@dataclass
class Machine:
    uuid: str
    name: str
    state: str = ""
    ostype: str = ""
    cpus: int = 0
    memory_mb: int = 0
    folder: str = ""
    # the first hard disk: its file, None without one
    disk: str | None = None
    # {nic number: (attachment, MAC)}
    nics: dict[int, tuple[str, str]] = field(default_factory=dict)
    template: dict | None = None
    managed: dict | None = None
    # how far its Guest Additions are up: 0 none or not yet, 1 the kernel
    # module, 2 the service guestcontrol needs, 3 the desktop's (seen 3 on a
    # running Windows 11 VM, VirtualBox 7.0.26; a stopped VM has no value)
    guest_level: int = 0
    # when it entered its state (showvminfo VMStateChangeTime, UTC): for a
    # running VM, when it started; None when VBoxManage gives none
    state_since: datetime.datetime | None = None

    @property
    def stopped(self) -> bool:
        return self.state in STOPPED

    def host_only_mac(self) -> str | None:
        """The MAC of its first host-only adapter, as the guest properties write it."""
        for number in sorted(self.nics):
            kind, mac = self.nics[number]
            if kind == "hostonly" and mac:
                return mac.upper()
        return None

    def to_dict(self) -> dict:
        return {"uuid": self.uuid, "name": self.name, "state": self.state, "ostype": self.ostype,
                "cpus": self.cpus, "memory_mb": self.memory_mb, "disk": self.disk,
                "template": self.template, "managed": self.managed,
                "host_only": self.host_only_mac() is not None}


def machine_from_info(info: dict[str, str], template: str | None, managed: str | None) -> Machine:
    def number(key: str) -> int:
        try:
            return int(info.get(key) or 0)
        except ValueError:
            return 0

    disk = None
    for key, value in info.items():
        # "<controller>-<port>-<device>"="<file>" for an attached medium; the
        # same key with ImageUUID in it is its uuid
        if re.fullmatch(r"[^-]+-\d+-\d+", key) and (value.startswith("/") or ":\\" in value):
            if not value.lower().endswith((".iso", ".dmg", ".img")):
                disk = value
                break
    nics = {}
    for key, value in info.items():
        m = re.fullmatch(r"nic(\d+)", key)
        if m and value != "none":
            nics[int(m.group(1))] = (value, info.get(f"macaddress{m.group(1)}", ""))
    cfg = info.get("CfgFile", "")
    return Machine(uuid=info.get("UUID", ""), name=info.get("name", ""), state=info.get("VMState", ""),
                   ostype=info.get("ostype", ""), cpus=number("cpus"), memory_mb=number("memory"),
                   folder=str(Path(cfg).parent) if cfg else "", disk=disk, nics=nics,
                   template=_mark(template), managed=_mark(managed),
                   guest_level=number("GuestAdditionsRunLevel"),
                   state_since=state_time(info.get("VMStateChangeTime", "")))


def state_time(text: str) -> datetime.datetime | None:
    """VMStateChangeTime ("2026-12-12T18:53:57.287000000", UTC, nanoseconds) as an aware datetime."""
    try:
        return datetime.datetime.fromisoformat(text[:19]).replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None


async def extradata(vm: str, key: str) -> str | None:
    out = await vbox("getextradata", vm, key)
    if out.strip() == "No value set!":
        return None
    return out.split("Value:", 1)[1].strip() if "Value:" in out else None


async def set_extradata(vm: str, key: str, value: dict | None) -> None:
    """A mark put on, or taken off (None)."""
    if value is None:
        await vbox("setextradata", vm, key)
    else:
        await vbox("setextradata", vm, key, json.dumps(value, sort_keys=True))


async def all_extradata(vm: str) -> dict[str, str]:
    """Every mark of the VM, read at once."""
    found = {}
    for line in (await vbox("getextradata", vm, "enumerate")).splitlines():
        key, sep, value = line.removeprefix("Key: ").partition(", Value: ")
        if sep:
            found[key] = value.strip()
    return found


# a page that shows many machines reads each once (read_once)
_read_once: contextvars.ContextVar[dict | None] = contextvars.ContextVar("vbox_read_once", default=None)


@contextlib.contextmanager
def read_once():
    """Within it, machine() reads a VM once: the page's other reads of it
    (by name or by uuid) get the same answer. Only around building one
    answer, never around an action, which must see the VM as it is now."""
    token = _read_once.set({})
    try:
        yield
    finally:
        _read_once.reset(token)


async def _read_machine(vm: str) -> Machine:
    info, marks = await asyncio.gather(vbox("showvminfo", vm, "--machinereadable"), all_extradata(vm))
    return machine_from_info(parse_machine_readable(info), marks.get(TEMPLATE_KEY), marks.get(VM_KEY))


async def machine(vm: str) -> Machine:
    seen = _read_once.get()
    if seen is None:
        return await _read_machine(vm)
    if vm not in seen:
        seen[vm] = asyncio.ensure_future(_read_machine(vm))
    found = await seen[vm]
    for key in (found.name, found.uuid):
        seen.setdefault(key, seen[vm])
    return found


async def start_vm(m: Machine) -> None:
    """Started without a window."""
    await vbox("startvm", m.uuid, "--type", "headless")


async def stop_vm(m: Machine, how: str) -> None:
    """how: shutdown (the power button: the guest shuts down by itself) or
    poweroff (the plug pulled out)."""
    await vbox("controlvm", m.uuid, "acpipowerbutton" if how == "shutdown" else "poweroff")


async def machines() -> list[Machine]:
    """Every VM of this user; one that vanished meanwhile is left out."""
    async def one(uuid: str) -> Machine | None:
        try:
            return await machine(uuid)
        except VBoxError:
            return None

    found = await asyncio.gather(*(one(uuid) for _, uuid in parse_list(await vbox("list", "vms"))))
    return sorted((m for m in found if m is not None), key=lambda m: m.name.lower())


async def disk_capacity_mb(path: str) -> tuple[int, str]:
    """A disk's capacity in MB and its format (VDI, VMDK…)."""
    info = await vbox("showmediuminfo", "disk", path)
    capacity, fmt = 0, ""
    for line in info.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "Capacity":
            capacity = int(re.match(r"\s*(\d+)", value).group(1)) if re.match(r"\s*(\d+)", value) else 0
        elif key.strip() == "Storage format":
            fmt = value.strip()
    return capacity, fmt


async def disk_sizes(path: str) -> tuple[int, int, str]:
    """A disk's capacity and the space its file takes on the host, in
    bytes, and its format (showmediuminfo: "Capacity", "Size on disk", MB)."""
    info = await vbox("showmediuminfo", "disk", path)
    found = {}
    for line in info.splitlines():
        key, _, value = line.partition(":")
        m = re.match(r"\s*(\d+)", value)
        if key.strip() in ("Capacity", "Size on disk") and m:
            found[key.strip()] = int(m.group(1)) * 1048576
        elif key.strip() == "Storage format":
            found["format"] = value.strip()
    return found.get("Capacity", 0), found.get("Size on disk", 0), found.get("format", "")


_METRIC = re.compile(r"^(?P<vm>.+?)\s+(?P<metric>CPU/Load/(?:User|Kernel))\s+(?P<values>.*)$")


def parse_cpu_load(text: str, vm: str | None = None) -> float | None:
    """metrics query <vm> CPU/Load/User,CPU/Load/Kernel: the VM process's
    user and kernel time, percent of the whole host (*verified*, VirtualBox
    7.0.26: 3.4-5.9% for a process at 40-48% of one core on 12 cores); the
    last value of each, summed; vm: the VM's name in the answer (None:
    any but the host's). None: no value (a VM not running)."""
    total, seen = 0.0, False
    for line in text.splitlines():
        m = _METRIC.match(line.strip())
        if not m or (m.group("vm") != vm if vm else m.group("vm") == "host"):
            continue
        values = [v.strip().rstrip("%") for v in m.group("values").split(",") if v.strip()]
        try:
            total += float(values[-1]) if values else 0.0
        except ValueError:
            continue
        seen = seen or bool(values)
    return round(total, 1) if seen else None


async def cpu_load(vm: str) -> float | None:
    """The CPU of the VM (name or UUID) now, percent of the whole host;
    None when none is measured (it is not running). The answer names the
    VM by its name whatever it was asked by (*verified*)."""
    return (await load(vm))[0]


_RAM = re.compile(r"^(?P<vm>.+?)\s+RAM/Usage/Used\s+(?P<values>\d[\d, ]*)\s*kB\s*$")


def parse_memory_used(text: str, vm: str | None = None) -> int | None:
    """metrics query <vm> RAM/Usage/Used: the memory the VM takes on the
    host, in bytes (*verified* on a running Debian VM without the Guest
    Additions, VirtualBox 7: "RAM/Usage/Used 1101532 kB" of its 2048 MB);
    the last value. None: none (not running, or not collected)."""
    for line in text.splitlines():
        m = _RAM.match(line.strip())
        if m and (m.group("vm") == vm if vm else m.group("vm") != "host"):
            return int(m.group("values").split(",")[-1].strip()) * 1024
    return None


_EMPTY_CPU = re.compile(r"^(\S.*?)\s+CPU/Load/User\s*$")


def not_collected(text: str) -> bool:
    """Whether the answer lists the VM's CPU with no value: it runs, and
    VirtualBox does not collect its metrics (*verified*, VirtualBox 7: a
    stopped VM has no line; a running one has empty lines until "metrics
    setup" is run for it, which the VirtualBox window does while it is
    open)."""
    return any(m.group(1) != "host" for m in map(_EMPTY_CPU.match, text.splitlines()) if m)


async def load(vm: str) -> tuple[float | None, int | None]:
    """(CPU percent of the whole host, memory used in bytes) of the VM now,
    in one query; a running VM whose metrics are not collected has them
    collected from now on, and gives None this time."""
    text = await vbox("metrics", "query", vm, "CPU/Load/User,CPU/Load/Kernel,RAM/Usage/Used")
    cpu = parse_cpu_load(text)
    if cpu is None and not_collected(text):
        await vbox("metrics", "setup", "--period", "5", "--samples", "1", vm)
    return cpu, parse_memory_used(text)


def parse_net_counters(text: str) -> tuple[int, int] | None:
    """debugvm statistics --pattern /Public/NetAdapter/*: the bytes received
    and sent by all its adapters (*verified* growing with the traffic,
    VirtualBox 7.0.26; Net/Rate of metrics stayed 0 B/s on the same VM)."""
    rx = tx = 0
    seen = False
    for value, name in re.findall(r'<Counter c="(\d+)"[^>]*name="/Public/NetAdapter/\d+/(Bytes\w+)"', text):
        seen = True
        if name == "BytesReceived":
            rx += int(value)
        elif name == "BytesTransmitted":
            tx += int(value)
    return (rx, tx) if seen else None


async def net_counters(vm: str) -> tuple[int, int] | None:
    """VBoxError when the VM is not running."""
    return parse_net_counters(await vbox("debugvm", vm, "statistics", "--pattern", "/Public/NetAdapter/*"))


async def template_problems(m: Machine) -> list[str]:
    """What keeps a VM from being a template (none: it may be one)."""
    problems = []
    if not m.disk:
        problems.append("it has no hard disk")
    else:
        try:
            _, fmt = await disk_capacity_mb(m.disk)
        except VBoxError as exc:
            problems.append(f"its disk cannot be read: {exc}")
        else:
            if fmt.upper() != "VDI":
                problems.append(f"its disk is {fmt or 'of an unknown format'}: VirtualBox grows only a VDI (convert it with VBoxManage clonemedium --format VDI)")
    if m.host_only_mac() is None:
        problems.append("it has no host-only network adapter: OmniaCLI reaches the new VMs through one")
    if m.managed is not None:
        problems.append("it is a VM made by OmniaCLI from a template")
    return problems


# --- the passwords of the guests' root -----------------------------------


def load_passwords(path: Path) -> dict[str, dict]:
    """{VM uuid: {name, user, password}}; no file, none."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError) as exc:
        raise VBoxError(f"cannot read {path}: {exc}") from exc
    return {str(k): v for k, v in data.items() if isinstance(v, dict) and v.get("password")}


def save_passwords(path: Path, passwords: dict[str, dict]) -> None:
    """Written atomically, readable by its owner only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(yaml.safe_dump(passwords, sort_keys=True, allow_unicode=True))
    os.replace(tmp, path)


def new_password() -> str:
    return "".join(secrets.choice(_PASSWORD_CHARS) for _ in range(PASSWORD_LENGTH))


# --- the guest ---------------------------------------------------------------


class Guest:
    """Commands run in a running VM as root through its Guest Additions; the
    password goes in a file of a private folder, never on a command line."""

    def __init__(self, vm: str, password: str, folder: Path, user: str = GUEST_USER):
        self.vm, self.folder, self.user = vm, folder, user
        self.password_file = folder / "guest_password"
        self.set_password(password)

    def set_password(self, password: str) -> None:
        fd = os.open(self.password_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(password)

    def _auth(self) -> list[str]:
        return ["--username", self.user, "--passwordfile", str(self.password_file)]

    async def capture(self, exe: str, *args: str, timeout: float = CALL_TIMEOUT) -> tuple[int, str]:
        cmd = [VBOXMANAGE, "guestcontrol", self.vm, "run", *self._auth(), "--exe", exe]
        if args:
            cmd += ["--", *args]
        return await capture(cmd, timeout=timeout)

    async def run(self, job: Job, exe: str, *args: str, timeout: float = CALL_TIMEOUT, check: bool = True,
                  env: dict[str, str] | None = None) -> int:
        """check False: its exit code, as VBoxManage gives it (guest_exit).
        env: variables added to the program's environment (--putenv)."""
        cmd = [VBOXMANAGE, "guestcontrol", self.vm, "run", *self._auth(),
               *[f"--putenv={k}={v}" for k, v in sorted((env or {}).items())], "--exe", exe]
        if args:
            cmd += ["--", *args]
        return await run(job, cmd, timeout=timeout, check=check)

    async def copy_to(self, job: Job, files: list[Path], target: str) -> None:
        """The files into a folder of root's only. guestcontrol mkdir is not
        used: its --mode reads 700 (and 0700) as decimal, d-w-rwxr-T
        (*verified*, 7.0.26); and copyto refuses a target folder that exists
        unless its name ends with / (*verified*)."""
        await self.run(job, "/bin/mkdir", "-p", "-m", "700", target)
        await run(job, [VBOXMANAGE, "guestcontrol", self.vm, "copyto", *self._auth(),
                        "--target-directory", target.rstrip("/") + "/", *[str(f) for f in files]],
                  timeout=CALL_TIMEOUT)

    async def boot_id(self) -> str:
        code, out = await self.capture("/bin/cat", "/proc/sys/kernel/random/boot_id", timeout=30)
        return out.strip() if code == 0 else ""

    async def wait_rebooted(self, job: Job, old_boot: str, timeout: float = READY_TIMEOUT) -> None:
        """Until it answers from a new boot (before that, it may still be
        the one shutting down)."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            await self.wait_ready(job, timeout)
            if await self.boot_id() not in ("", old_boot):
                return
            if asyncio.get_running_loop().time() > deadline:
                raise JobFailed(f"{self.vm}: it did not restart within {timeout:.0f} s")
            await asyncio.sleep(POLL)

    async def wait_ready(self, job: Job, timeout: float = READY_TIMEOUT) -> None:
        """Until a command runs in it: its Guest Additions answer, root logs in."""
        job.log(f"Waiting for the Guest Additions of {self.vm} (at most {timeout:.0f} s)")
        deadline = asyncio.get_running_loop().time() + timeout
        last = ""
        while True:
            code, out = await self.capture("/bin/true", timeout=30)
            if code == 0:
                return
            last = out.splitlines()[-1] if out else f"exit {code}"
            if "authentication" in out.lower() or "logon failure" in out.lower():
                raise JobFailed(f"{self.vm}: root's password was refused ({last})")
            if asyncio.get_running_loop().time() > deadline:
                raise JobFailed(f"{self.vm}: no Guest Additions answered within {timeout:.0f} s ({last}): "
                                "are they installed in the template?")
            await asyncio.sleep(POLL)


_SHARED_FOLDER = re.compile(r"^Name: '(?P<name>[^']*)', Host path: '(?P<path>[^']*)' "
                            r"\((?P<kind>[a-z]+) mapping\)(?P<rest>.*)$")


def parse_shared_folders(text: str) -> list[dict]:
    """The shared folders in showvminfo's human output (the machine-readable
    one leaves out their mount points), as VirtualBox 7.0.26 writes them:
    Name: 'share', Host path: '/srv/share' (machine mapping), writable,
    auto-mount, mount-point: 'S:'. Each: name, path, kind (machine or
    transient), automount, mount_point ("" none), readonly."""
    found = []
    for line in text.splitlines():
        m = _SHARED_FOLDER.match(line.strip())
        if m:
            point = re.search(r"mount-point: '([^']*)'", m["rest"])
            how = m["rest"].split("mount-point:")[0]
            found.append({"name": m["name"], "path": m["path"], "kind": m["kind"],
                          "automount": "auto-mount" in m["rest"], "mount_point": point.group(1) if point else "",
                          "readonly": bool(re.search(r"\bread-?only\b", how))})
    return found


async def shared_folders(vm: str) -> list[dict]:
    return parse_shared_folders(await vbox("showvminfo", vm))


async def add_shared_folder(vm: str, name: str, path: str, letter: str = "", readonly: bool = False) -> None:
    """A permanent shared folder (the VM stopped). With letter, mounted on
    it by the Guest Additions at the VM's start (*verified*: a Windows 11
    guest, VirtualBox 7.0.26, S: seen by guestcontrol's commands too);
    without, not mounted at all (an auto-mounted folder with no letter takes
    one the guest picks, and moves the others' letters)."""
    await vbox("sharedfolder", "add", vm, "--name", name, "--hostpath", path,
               *(["--readonly"] if readonly else []),
               *(["--automount", f"--auto-mount-point={letter}:"] if letter else []))


async def remove_shared_folder(vm: str, name: str) -> None:
    await vbox("sharedfolder", "remove", vm, "--name", name)


def guest_exit(code: int) -> int | None:
    """What guestcontrol run's exit code says of the program in the guest:
    0 it succeeded; 32 + its own exit code when it failed (*verified*,
    VirtualBox 7.0.26, Windows guest: exit 3 -> 35, exit 1 -> 33); None when
    VBoxManage could not run it at all (1: a program that does not exist,
    a refused login)."""
    if code == 0:
        return 0
    return code - 32 if code >= 32 else None


async def host_only_address(vm: str, mac: str, since: str = "", timeout: float = ADDRESS_TIMEOUT) -> str:
    """The IPv4 address the guest reports for the adapter of that MAC,
    written at or after since (an ISO time of VirtualBox's; '' any)."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        props = parse_properties(await vbox("guestproperty", "enumerate", vm))
        for key, (value, stamp) in props.items():
            m = re.fullmatch(r"/VirtualBox/GuestInfo/Net/(\d+)/MAC", key)
            if m and value.upper() == mac and stamp >= since:
                ip = props.get(f"/VirtualBox/GuestInfo/Net/{m.group(1)}/V4/IP")
                if ip and ip[0] and ip[1] >= since:
                    return ip[0]
        if asyncio.get_running_loop().time() > deadline:
            raise JobFailed(f"{vm}: its host-only adapter ({mac}) got no address within {timeout:.0f} s: "
                            "does the template bring it up at boot (docs/vms.md)?")
        await asyncio.sleep(POLL)


def _utc_now() -> str:
    """VirtualBox's timestamps: UTC, ISO, Z."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def host_name_of(name: str) -> str:
    """A VM's host name from its name: lower case, letters digits and -."""
    host = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:MAX_NAME]
    return host or "vm"


_FIRST_RUN = Path(__file__).with_name("vm_first_run.sh")


@dataclass
class NewMachine:
    template: str
    name: str
    disk_gb: int
    cpus: int
    memory_mb: int


def check_new(spec: NewMachine, existing: set[str], links: set[str]) -> None:
    """Refuse a request before any job: ValueError with the reason."""
    if not NAME.fullmatch(spec.name) or len(spec.name) > MAX_NAME:
        raise ValueError("A VM's name is letters, digits and . _ - (it names its link too), at most 63")
    if spec.name in existing:
        raise ValueError(f"A VM named {spec.name} already exists")
    if spec.name in links:
        raise ValueError(f"A link named {spec.name} already exists: the new VM's link takes its name")
    if not 1 <= spec.cpus <= 64:
        raise ValueError("CPUs: from 1 to 64")
    if not 256 <= spec.memory_mb <= 1024 * 1024:
        raise ValueError("Memory: from 256 MB")
    if not 1 <= spec.disk_gb <= 64 * 1024:
        raise ValueError("Disk: from 1 GB")


async def create(job: Job, spec: NewMachine, *, passwords_file: Path, private_dir: Path,
                 public_key: str, link_name_here: str,
                 save_link: Callable[[LinkTarget], Awaitable[None]]) -> LinkTarget:
    """The job that makes a VM from a template (see the module's text);
    save_link stores the VM's link (the app's links) and returns when it
    is saved. link_name_here: this OmniaCLI's name in the VM's users (its
    link token there, role admin)."""
    template = await machine(spec.template)
    if template.template is None:
        raise JobFailed(f"{spec.template} is not a template")
    if not template.stopped:
        raise JobFailed(f"The template {template.name} is {template.state}: shut it down first")
    problems = await template_problems(template)
    if problems:
        raise JobFailed(f"The template {template.name}: " + "; ".join(problems))
    template_password = load_passwords(passwords_file).get(template.uuid, {}).get("password")
    if not template_password:
        raise JobFailed(f"No root password of the template {template.name}: mark it as template again")

    base = str(Path(template.folder).parent) if template.folder else ""
    job.log(f"--- clone of {template.name} as {spec.name}" + (f" in {base}" if base else ""))
    await run(job, [VBOXMANAGE, "clonevm", template.uuid, "--name", spec.name, "--mode", "machine", "--register",
                    *(["--basefolder", base] if base else [])], timeout=CLONE_TIMEOUT)
    vm = await machine(spec.name)
    await set_extradata(vm.uuid, TEMPLATE_KEY, None)
    await set_extradata(vm.uuid, VM_KEY, {"template": template.name, "link": spec.name})
    passwords = load_passwords(passwords_file)
    passwords[vm.uuid] = {"name": spec.name, "user": GUEST_USER, "password": template_password}
    save_passwords(passwords_file, passwords)

    job.log("--- disk, CPUs, memory")
    if not vm.disk:
        raise JobFailed(f"{spec.name}: the clone has no disk")
    want = spec.disk_gb * 1024
    capacity, _ = await disk_capacity_mb(vm.disk)
    if want > capacity:
        await run(job, [VBOXMANAGE, "modifymedium", "disk", vm.disk, "--resize", str(want)], timeout=CALL_TIMEOUT)
        capacity, fmt = await disk_capacity_mb(vm.disk)
        if capacity < want:
            raise JobFailed(f"{spec.name}: its {fmt} disk is still {capacity} MB after the resize to {want} MB")
    else:
        job.log(f"The disk is {capacity} MB already: left as it is")
    await run(job, [VBOXMANAGE, "modifyvm", vm.uuid, "--cpus", str(spec.cpus), "--memory", str(spec.memory_mb)])
    mac = vm.host_only_mac()
    if mac is None:
        raise JobFailed(f"{spec.name}: no host-only adapter")

    job.log("--- first run in the VM")
    await run(job, [VBOXMANAGE, "startvm", vm.uuid, "--type", "headless"], timeout=CALL_TIMEOUT)
    folder = Path(tempfile.mkdtemp(prefix="vm-", dir=private_dir))
    try:
        guest = Guest(vm.uuid, template_password, folder)
        await guest.wait_ready(job)
        code, port = await guest.capture(
            "/bin/sh", "-c", '. /etc/default/omniacli 2>/dev/null; echo "${OMNIACLI_PORT:-8090}"')
        port = port.strip().splitlines()[-1] if code == 0 and port.strip() else "8090"
        if not port.isdigit():
            raise JobFailed(f"{spec.name}: OMNIACLI_PORT in /etc/default/omniacli is {port!r}")
        # the link as it will be: its line of authorized_keys and sshd's block come from it
        token = new_token()
        draft = LinkTarget(name=spec.name, url=f"http://127.0.0.1:{port}", token="-",
                           ssh=SshRoute(host="127.0.0.1", user=LINK_SSH_USER, host_key="-"))
        new_root = new_password()
        files = {
            "first_run.sh": _FIRST_RUN.read_text(encoding="utf-8"),
            "params": "".join(f"{k}={shlex.quote(v)}\n" for k, v in {
                "VM_HOSTNAME": host_name_of(spec.name), "LINK_SSH_USER": LINK_SSH_USER,
                "LINK_NAME": link_name_here, "LINK_HASH": hash_token(token)}.items()),
            "authorized_keys": sshlinks.authorized_line(public_key, draft) + "\n",
            "sshd_block": sshlinks.sshd_block(draft) + "\n",
            "root_password": new_root + "\n",
        }
        paths = []
        for name, text in files.items():
            path = folder / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            paths.append(path)
        await guest.copy_to(job, paths, GUEST_DIR)
        await guest.run(job, "/bin/sh", f"{GUEST_DIR}/first_run.sh", timeout=900)
        # root's password is the new one from here on
        guest.set_password(new_root)
        passwords = load_passwords(passwords_file)
        passwords[vm.uuid] = {"name": spec.name, "user": GUEST_USER, "password": new_root}
        save_passwords(passwords_file, passwords)
        job.log("Root's new password saved (Virtual machines page)")

        job.log("--- restart, for the new machine-id")
        old_boot = await guest.boot_id()
        since = _utc_now()
        await guest.capture("/bin/systemctl", "reboot", timeout=30)
        await guest.wait_rebooted(job, old_boot)
        address = await host_only_address(vm.uuid, mac, since)
        job.log(f"Host-only address: {address}")
        code, key = await guest.capture("/bin/cat", "/etc/ssh/ssh_host_ed25519_key.pub")
        parts = key.split()
        if code or len(parts) < 2:
            raise JobFailed(f"{spec.name}: cannot read its SSH host key ({key})")
        host_key = f"{parts[0]} {parts[1]}"
    finally:
        shutil.rmtree(folder, ignore_errors=True)

    try:
        link = parse_link(spec.name, {"url": f"http://127.0.0.1:{port}", "token": token, "ssh": {
            "host": address, "port": 22, "user": LINK_SSH_USER, "host_key": host_key}})
    except ConfigError as exc:
        raise JobFailed(f"{spec.name}: its link: {exc}") from None
    await save_link(link)
    return link
