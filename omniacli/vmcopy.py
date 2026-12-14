# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A VirtualBox VM copied to a linked OmniaCLI (docs/vms.md).

The sender reads the VM's folder as it is (its .vbox, its disks, its
snapshots) and sends it through the link in blocks; the receiver keeps it
in a storage of its own, a folder with a name (vm_storages.yaml):

    disk1: /srv/omniacli/vms-1
    disk2: /srv/omniacli/vms-2

Each VM has a folder of its own there, <storage>/<VM name>. While it comes
in, it is in <storage>/.incoming/<key>; what came stays there when the
transfer stops, and the next copy of the same VM goes on from it: every
block says where it starts (offset), and the receiver takes it only at the
end of what it has. At the end the receiver checks the sha256 of every
file, and only then the folder gets its name and the VM is registered.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import time
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from pathlib import Path

import httpx
import yaml

from . import linkcopy, vbox
from .config import ConfigError, LinkTarget
from .jobs import Job, JobFailed
from .links import describe_error

STORAGE_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
KEY = re.compile(r"[a-f0-9]{32}")
INCOMING = ".incoming"
# a block of a file: one request of the transfer
BLOCK = 16 << 20
# kept free on the receiving disk beyond the VM
MARGIN = 5 << 30
DVD_FILES = (".iso", ".cdr", ".dmg")


# a network that drops: how long a copy waits for it, trying again
RETRY_FOR = 900.0
RETRY_WAIT = 10.0
BLOCK_TIMEOUT = httpx.Timeout(300.0, connect=10.0)


class CopyRefused(Exception):
    """The VM, the storage or a block cannot be taken; the text says why."""


class OffsetMismatch(Exception):
    """A block that does not start where the file ends: size is its end now."""

    def __init__(self, size: int):
        super().__init__(f"the file has {size} bytes")
        self.size = size


# --- the storages of the receiver ------------------------------------------


def parse_storages(data) -> dict[str, Path]:
    if data in (None, ""):
        return {}
    if not isinstance(data, dict):
        raise ConfigError("the storages of the virtual machines are {name: folder}")
    found: dict[str, Path] = {}
    for name, folder in data.items():
        name, folder = str(name).strip(), str(folder or "").strip().rstrip("/")
        if not STORAGE_NAME.fullmatch(name):
            raise ConfigError(f"storage {name!r}: a name is letters a-z, digits and -, at most 32")
        path = Path(folder)
        if not folder or not path.is_absolute() or ".." in path.parts:
            raise ConfigError(f"storage {name}: an absolute folder is needed")
        if path in found.values():
            raise ConfigError(f"storage {name}: {folder} is another storage's folder")
        found[name] = path
    return found


def load_storages(path: Path) -> dict[str, Path]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    return parse_storages(data)


def save_storages(path: Path, storages: dict[str, Path]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(yaml.safe_dump({n: str(p) for n, p in sorted(storages.items())}, sort_keys=False),
                   encoding="utf-8")
    os.replace(tmp, path)


def storage_problem(folder: Path) -> str:
    """Why nothing can be kept there now, "" when it can. A disk not
    mounted leaves the empty folder of its mount point on the root disk:
    root's, so not writable."""
    if not folder.is_dir():
        return "the folder does not exist (its disk is not mounted?)"
    if not os.access(folder, os.W_OK | os.X_OK):
        return "OmniaCLI cannot write there (its disk is not mounted, or the folder is another user's)"
    return ""


def storage_row(name: str, folder: Path) -> dict:
    problem = storage_problem(folder)
    row = {"name": name, "folder": str(folder), "problem": problem, "free": 0, "total": 0, "vms": [],
           "incoming": []}
    if not problem:
        usage = shutil.disk_usage(folder)
        row.update(free=usage.free, total=usage.total,
                   vms=sorted(p.name for p in folder.iterdir()
                              if p.is_dir() and not p.name.startswith(".") and p.name != "lost+found"),
                   incoming=incoming(folder))
    return row


# --- the sender: what a VM is made of ---------------------------------------


@dataclass
class VmFile:
    path: str  # relative to the VM's folder, with /
    size: int
    mtime_ns: int


def relative(path: str) -> Path:
    """A path of a VM's folder as the other side names it: inside it."""
    parts = path.split("/")
    if not path or any(p in ("", ".", "..") or "\x00" in p or "\\" in p for p in parts):
        raise CopyRefused(f"no path {path!r} in a VM's folder")
    return Path(*parts)


def attachments(info: dict[str, str]) -> dict[str, str]:
    """{"<controller>-<port>-<device>": file} of showvminfo
    --machinereadable: the disks and the DVDs in it, no empty drive."""
    controllers = {v for k, v in info.items() if re.fullmatch(r"storagecontrollername\d+", k)}
    found = {}
    for key, value in info.items():
        m = re.fullmatch(r"(.+)-(\d+)-(\d+)", key)
        if m and m.group(1) in controllers and value.startswith("/"):
            found[key] = value
    return found


def disks_in(config: Path) -> list[str]:
    """Where the .vbox says its hard disks are, its snapshots' parents too
    (showvminfo names only the last of a chain)."""
    try:
        root = ElementTree.parse(config).getroot()
    except (OSError, ElementTree.ParseError) as exc:
        raise CopyRefused(f"cannot read {config}: {exc}") from None
    return [e.get("location", "") for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "HardDisk"]


def vm_files(info: dict[str, str]) -> list[VmFile]:
    """The files to copy: the VM's folder whole, but its logs. Refused when
    a disk of it is elsewhere: the copy would lack it."""
    config = Path(info.get("CfgFile") or "")
    if not config.is_file():
        raise CopyRefused(f"its file {config} is not there")
    folder = config.parent
    # a path the .vbox gives relative is in the VM's folder
    disks = {f for f in attachments(info).values() if not f.lower().endswith(DVD_FILES)}
    disks |= {str(Path(os.path.normpath(folder / f))) for f in disks_in(config)}
    elsewhere = sorted(f for f in disks if not Path(f).is_relative_to(folder))
    if elsewhere:
        raise CopyRefused(f"a disk of it is outside its folder {folder}: {', '.join(elsewhere)} "
                          "(move it there with VirtualBox's Virtual Media Manager, or VBoxManage movevm)")
    others = sorted(p.name for p in folder.glob("*.vbox") if p != config)
    if others:
        raise CopyRefused(f"its folder {folder} holds other VMs too: {', '.join(others)}")
    found = []
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not (Path(root) == folder and d == "Logs"))
        for name in sorted(names):
            full = Path(root) / name
            if full.is_symlink() or not full.is_file() or name.endswith((".vbox-prev", ".vbox-tmp")):
                continue
            stat = full.stat()
            found.append(VmFile(full.relative_to(folder).as_posix(), stat.st_size, stat.st_mtime_ns))
    return found


def copy_key(uuid: str) -> str:
    """The same for every copy of the VM: one that stopped goes on."""
    return hashlib.sha256(f"omniacli vm copy {uuid}".encode()).hexdigest()[:32]


def read_block(path: Path, offset: int) -> bytes:
    with open(path, "rb") as fh:
        fh.seek(offset)
        return fh.read(BLOCK)


def hash_part(path: Path, digest, end: int) -> None:
    """The first end bytes of the file into digest."""
    with open(path, "rb") as fh:
        left = end
        while left:
            chunk = fh.read(min(BLOCK, left))
            if not chunk:
                raise CopyRefused(f"{path.name} became shorter")
            digest.update(chunk)
            left -= len(chunk)


# --- the receiver -----------------------------------------------------------


def incoming_folder(storage: Path, key: str) -> Path:
    if not KEY.fullmatch(key):
        raise CopyRefused("no such transfer")
    return storage / INCOMING / key


def _manifest(storage: Path, key: str) -> Path:
    return incoming_folder(storage, key).with_name(f"{key}.json")


def _read_manifest(storage: Path, key: str) -> dict:
    try:
        data = json.loads(_manifest(storage, key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def incoming(storage: Path) -> list[dict]:
    """The transfers not finished: their VM, the bytes here and in all."""
    found = []
    folder = storage / INCOMING
    for one in sorted(folder.iterdir()) if folder.is_dir() else []:
        if one.is_dir() and KEY.fullmatch(one.name):
            data = _read_manifest(storage, one.name)
            found.append({"key": one.name, "vm": str(data.get("vm") or "?"),
                          "have": sum(p.stat().st_size for p in one.rglob("*") if p.is_file()),
                          "size": sum(int(f[0]) for f in (data.get("files") or {}).values())})
    return found


def discard(storage: Path, key: str) -> None:
    folder = incoming_folder(storage, key)
    if not folder.is_dir():
        raise CopyRefused("no such transfer")
    shutil.rmtree(folder)
    _manifest(storage, key).unlink(missing_ok=True)


def begin(storage: Path, key: str, vm: str, files: list[dict]) -> dict[str, int]:
    """A transfer begun, or gone on: {path: bytes already here}. A file
    that is no longer part of the VM is removed; one that changed there
    since (its size or its time) is taken from the start."""
    problem = storage_problem(storage)
    if problem:
        raise CopyRefused(f"{storage}: {problem}")
    wanted: dict[str, int] = {}
    stamps: dict[str, list[int]] = {}
    for entry in files:
        path = str(entry.get("path") or "")
        relative(path)
        wanted[path] = int(entry.get("size") or 0)
        stamps[path] = [wanted[path], int(entry.get("mtime_ns") or 0)]
    if not any(p.endswith(".vbox") and "/" not in p for p in wanted):
        raise CopyRefused("no .vbox file: not a VM")
    folder = incoming_folder(storage, key)
    folder.mkdir(parents=True, exist_ok=True, mode=0o750)
    before = _read_manifest(storage, key).get("files") or {}
    have: dict[str, int] = {}
    for full in [p for p in folder.rglob("*") if p.is_file()]:
        rel = full.relative_to(folder).as_posix()
        size = full.stat().st_size
        if rel not in wanted or before.get(rel) != stamps[rel] or size > wanted[rel]:
            full.unlink()
        else:
            have[rel] = size
    missing = sum(size - have.get(rel, 0) for rel, size in wanted.items())
    free = shutil.disk_usage(storage).free
    if free - missing < MARGIN:
        raise CopyRefused(f"{storage}: {free / 2**30:.1f} GiB free, {missing / 2**30:.1f} GiB to receive "
                          f"and {MARGIN >> 30} GiB to keep free")
    for rel in wanted:
        full = folder / relative(rel)
        full.parent.mkdir(parents=True, exist_ok=True)
        full.touch(exist_ok=True)
    _manifest(storage, key).write_text(json.dumps({"vm": vm, "files": stamps}), encoding="utf-8")
    return {rel: have.get(rel, 0) for rel in wanted}


def append(storage: Path, key: str, path: str, offset: int, data: bytes) -> int:
    """A block at the end of a file; its size then."""
    full = incoming_folder(storage, key) / relative(path)
    if not full.is_file():
        raise CopyRefused(f"{path} is not part of this transfer")
    with open(full, "r+b") as fh:
        size = fh.seek(0, os.SEEK_END)
        if size != offset:
            raise OffsetMismatch(size)
        fh.write(data)
    return offset + len(data)


def verify(storage: Path, key: str, sums: dict[str, str]) -> None:
    """Every file here with the sha256 the sender has; a wrong one is
    emptied, so that the next copy sends it again."""
    folder = incoming_folder(storage, key)
    here = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}
    if here != set(sums):
        raise CopyRefused("the files here are not those of the VM: copy it again")
    wrong = []
    for rel, wanted in sums.items():
        digest = hashlib.sha256()
        full = folder / relative(rel)
        hash_part(full, digest, full.stat().st_size)
        if digest.hexdigest() != wanted:
            os.truncate(full, 0)
            wrong.append(rel)
    if wrong:
        raise CopyRefused(f"{', '.join(wrong)} did not come whole (sha256): copy it again")


def settle(storage: Path, key: str, name: str) -> Path:
    """The transfer's folder gets the VM's name; its .vbox there."""
    if "/" in name or name in ("", ".", "..") or name.startswith(".") or "\x00" in name:
        raise CopyRefused(f"no folder named {name!r}")
    final = storage / name
    if final.exists():
        raise CopyRefused(f"{final} exists already")
    incoming_folder(storage, key).rename(final)
    return next(p for p in sorted(final.glob("*.vbox")))


def forget(storage: Path, key: str) -> None:
    """The transfer is over: the VM is this OmniaCLI's."""
    _manifest(storage, key).unlink(missing_ok=True)


def unsettle(storage: Path, key: str, name: str) -> None:
    """Back to a transfer: VirtualBox did not take the VM, and the next
    copy must not send it all again."""
    (storage / name).rename(incoming_folder(storage, key))


def version_of(text: str) -> tuple[int, int]:
    """7.0.26r168464 -> (7, 0): a .vbox of a later one cannot be opened."""
    m = re.match(r"(\d+)\.(\d+)", text.strip())
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


async def details(vm: str) -> dict[str, str]:
    return vbox.parse_machine_readable(await vbox.vbox("showvminfo", vm, "--machinereadable"))


async def host_adapters() -> dict[str, set[str]]:
    """The network adapters a VM may use here, by kind."""
    found = {}
    for kind, what in (("bridged", "bridgedifs"), ("hostonly", "hostonlyifs")):
        text = await vbox.vbox("list", what)
        found[kind] = set(re.findall(r"^Name:\s+(.+?)\s*$", text, re.MULTILINE))
    return found


async def register(job: Job, config: Path, uuid: str, memory_mb: int, cpus: int) -> None:
    """The VM whose .vbox came here, VirtualBox's of this computer: with the
    memory and the CPUs asked for, and without what only the other computer
    has (folders shared with it, discs in its drives, its network adapters),
    which would keep it from starting. Not registered when this fails."""
    await vbox.vbox("registervm", str(config))
    try:
        await vbox.vbox("modifyvm", uuid, "--memory", str(memory_mb), "--cpus", str(cpus))
        job.log(f"--- {memory_mb} MB of memory, {cpus} CPUs")
        for folder in await vbox.shared_folders(uuid):
            if folder["kind"] == "machine" and not Path(folder["path"]).is_dir():
                await vbox.remove_shared_folder(uuid, folder["name"])
                job.log(f"--- its shared folder {folder['name']} ({folder['path']}) does not exist here: removed")
        info = await details(uuid)
        for where, file in attachments(info).items():
            if file.lower().endswith(DVD_FILES) and not Path(file).is_file():
                controller, port, device = where.rsplit("-", 2)
                await vbox.vbox("storageattach", uuid, "--storagectl", controller, "--port", port,
                                "--device", device, "--type", "dvddrive", "--medium", "emptydrive")
                job.log(f"--- the disc {file} is not here: its drive is empty")
        adapters = await host_adapters()
        for n in range(1, 9):
            kind = info.get(f"nic{n}", "none")
            name = info.get({"bridged": f"bridgeadapter{n}", "hostonly": f"hostonlyadapter{n}"}.get(kind, ""), "")
            if kind in adapters and name not in adapters[kind]:
                await vbox.vbox("modifyvm", uuid, f"--nic{n}", "nat")
                job.log(f"--- its network adapter {n} was {kind} on {name or 'none'}, which is not here: "
                        "it is NAT now (it reaches the network, the network does not reach it)")
    except BaseException:
        await vbox.vbox("unregistervm", uuid)
        raise


# --- the sender: the transfer -----------------------------------------------


class Sender:
    """One copy: the files of the VM sent through the link."""

    def __init__(self, job: Job, client: httpx.AsyncClient, link: LinkTarget, headers: dict, storage: str, key: str):
        self.job, self.client, self.link, self.headers = job, client, link, headers
        self.storage, self.key = storage, key
        self.total = self.sent = self.moved = 0
        self.said = -1
        self.started = time.monotonic()

    async def post(self, path: str, what: str, **kwargs) -> httpx.Response:
        """A request tried again while the network is down."""
        until = None
        headers = {**self.headers, **kwargs.pop("headers", {})}
        while True:
            try:
                resp = await self.client.post(path, headers=headers, timeout=BLOCK_TIMEOUT, **kwargs)
                # a proxy in between whose OmniaCLI is down
                down = f"HTTP {resp.status_code}" if resp.status_code in (502, 503, 504) else ""
            except httpx.TransportError as exc:
                down = describe_error(exc)
            if not down:
                if until is not None:
                    self.job.log(f"--- {self.link.name} answers again: going on")
                return resp
            now = time.monotonic()
            if until is None:
                until = now + RETRY_FOR
                self.job.log(f"--- {self.link.name}: {down}; trying again for {RETRY_FOR / 60:.0f} minutes")
            elif now > until:
                raise JobFailed(f"{self.link.name}: {down} while sending {what}. What was sent stays there: "
                                "copy the VM again to go on from it")
            await asyncio.sleep(RETRY_WAIT)

    def progress(self) -> None:
        percent = int(self.sent * 100 / self.total) if self.total else 100
        if percent // 5 != self.said // 5 or self.said < 0:
            speed = self.moved / max(time.monotonic() - self.started, 0.001) / 1e6
            self.job.log(f"{percent}% ({self.sent / 2**30:.1f} of {self.total / 2**30:.1f} GiB, {speed:.0f} MB/s)")
            self.said = percent

    async def send(self, folder: Path, files: list[VmFile], have: dict[str, int]) -> dict[str, str]:
        """What is missing there; the sha256 of every file."""
        self.total = sum(f.size for f in files)
        sums = {}
        for file in files:
            full, digest = folder / relative(file.path), hashlib.sha256()
            offset = min(int(have.get(file.path) or 0), file.size)
            if offset:
                self.job.log(f"--- {file.path}: {offset / 2**30:.1f} GiB are there already")
                await asyncio.to_thread(hash_part, full, digest, offset)
                self.sent += offset
            while offset < file.size:
                data = await asyncio.to_thread(read_block, full, offset)
                if not data:
                    raise JobFailed(f"{full} became shorter during the copy")
                end = await self._block(file.path, offset, data)
                await asyncio.to_thread(digest.update, data[:end - offset])
                self.sent += end - offset
                self.moved += end - offset
                offset = end
                self.progress()
            stat = full.stat()
            if (stat.st_size, stat.st_mtime_ns) != (file.size, file.mtime_ns):
                raise JobFailed(f"{full} changed during the copy: is the VM running? Copy it again, stopped")
            sums[file.path] = digest.hexdigest()
        return sums

    async def _block(self, path: str, offset: int, data: bytes) -> int:
        """Where the file ends there after the block."""
        resp = await self.post(f"/api/vm-copies/{self.key}/block", path, content=data,
                               headers={"Content-Type": "application/octet-stream"},
                               params={"storage": self.storage, "path": path, "offset": offset})
        if resp.status_code == 409:
            # the block came, its answer did not: it goes on from the end it has
            size = resp.json().get("size")
            if isinstance(size, int) and offset < size <= offset + len(data):
                return size
        if resp.status_code != 200:
            raise linkcopy.refused(self.link, resp, f"a part of {path}", needs="admin")
        return offset + len(data)
