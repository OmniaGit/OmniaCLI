# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What is done to a shared space (vmshares.py), each thing once: the pages,
the objects (objects/space), the linked OmniaCLIs and the commands sent to a
backup machine all come here.

Who reaches a space: the admins, always; a user it names, to read, or (from
the developer role) to write; a machine it names. A user who is no admin
never goes through a symbolic link of it: what an admin's link leads to was
given to the machines."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import puller, sharefiles, sharesync, vmshares
from .config import ConfigError, LinkTarget, Settings
from .jobs import Job, JobFailed, JobManager
from .links import LinkClients, link_headers
from .vmshares import READ, WRITE, Share, Shares


class SpaceRefused(Exception):
    """What was asked cannot be done; code: the HTTP status."""

    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.code = code


@dataclass
class CopyPlan:
    """What a copy between two spaces does: (path there, file here), and
    the paths there whose file is another one."""

    files: list[tuple[str, Path]] = field(default_factory=list)
    same: int = 0
    different: list[str] = field(default_factory=list)
    size: int = 0


def tree_size(root: Path) -> int:
    """The bytes of the files under root, symbolic links left out."""
    total = 0
    for folder, _, names in os.walk(root):
        for name in names:
            try:
                st = os.lstat(os.path.join(folder, name))
            except OSError:
                continue
            if not os.path.islink(os.path.join(folder, name)):
                total += st.st_size
    return total


@dataclass
class Spaces:
    settings: Settings
    jobs: JobManager
    clients: LinkClients
    # held while the machines' and the spaces' files change
    lock: asyncio.Lock
    # {name: VirtualMachine}, none when they cannot be read
    machines: Callable[[], dict]
    # one sync of a space with a link at a time, whoever starts it: each
    # keeps what the files were at its end
    _syncing: dict[tuple[str, str], asyncio.Lock] = field(default_factory=dict)

    # --- what there is ---------------------------------------------------------

    @property
    def state_dir(self) -> Path:
        """What the syncs know (sharesync.SpaceState)."""
        return self.settings.vm_shares_file.parent / "vm_shares_sync"

    def state(self, name: str) -> "sharesync.SpaceState":
        return sharesync.SpaceState(self.state_dir, name)

    def load(self) -> Shares:
        return vmshares.load(self.settings.vm_shares_file)

    def share(self, name: str) -> Share:
        try:
            found = self.load().shares.get(name)
        except ConfigError as exc:
            raise SpaceRefused(str(exc), 500) from None
        if found is None:
            raise SpaceRefused(f"No shared space {name}", 404)
        return found

    def root(self, name: str) -> Path:
        share = self.share(name)
        root = self.load().path(name)
        if share.own_folder:
            if not root.is_dir():
                raise SpaceRefused(f"the folder of the shared space {name} is not there: {root}", 409)
        else:
            root.mkdir(parents=True, exist_ok=True)
        return root

    def seen_by(self, share: Share) -> dict[str, "vmshares.MachineAccess"]:
        return vmshares.machines_of(share, {n: vm.shares for n, vm in self.machines().items()})

    def right(self, who: Any, share: Share) -> str:
        """What who (auth.Principal) may do with it: write, read or ""."""
        if who.can("admin"):
            return WRITE
        given = share.users.get(who.name, "") if who.kind == "user" and not who.scoped else ""
        return READ if given and not who.can("developer") else given

    def allow(self, who: Any, name: str, need: str = READ) -> Share:
        """The space, when who may read (write) it; one it may not even
        read is told as one that is not there."""
        share = self.share(name)
        right = self.right(who, share)
        if not right:
            raise SpaceRefused(f"No shared space {name}", 404)
        if need == WRITE and right != WRITE:
            raise SpaceRefused(f"{who.name} reads the shared space {name} and does not write in it", 403)
        return share

    def way(self, who: Any, name: str, path: str) -> Path:
        """The space's folder, when who may go to path from it."""
        root = self.root(name)
        if not who.can("admin"):
            here = root
            for part in sharefiles.parts(path):
                here = here / part
                if here.is_symlink():
                    raise SpaceRefused(f"{path}: behind a symbolic link, for the admins only", 403)
        return root

    def recipes(self, name: str) -> list[str]:
        """The builds whose files are in it (their sync)."""
        from . import builds
        return [b.name for b in builds.load(self.settings.builds_file).values() if any(s == name for s, _ in b.sync)]

    # --- the space itself --------------------------------------------------------

    def _write(self, config: Shares) -> None:
        vmshares.make_folders(config)
        vmshares.save(self.settings.vm_shares_file, config)

    async def set_folder(self, folder: str) -> None:
        """Where the spaces' folders are made."""
        async with self.lock:
            config = self.load()
            if folder and not os.path.isabs(folder):
                raise SpaceRefused("The folder is an absolute path")
            new = Path(folder) if folder else vmshares.default_folder(self.settings.vm_shares_file)
            if config.shares and new != config.folder:
                raise SpaceRefused("The shares' folder changes only while there is no share: "
                                   "their folders would stay behind")
            config.folder_set, config.folder = folder, new
            await asyncio.to_thread(self._write, config)

    def check(self, share: Share, before: Share | None) -> None:
        """Refuses a space that names what is not there; what it named
        before may be gone since, and does not keep it from being changed."""
        known_users = set(self.settings.users)
        for what, named, known, old in (
                ("link", set(share.links), set(self.settings.link_targets), set(before.links) if before else set()),
                ("virtual machine", set(share.machines or ()), set(self.machines()),
                 set(before.machines or ()) if before else set()),
                ("user", set(share.users), known_users, set(before.users) if before else set())):
            missing = sorted(named - known - old)
            if missing:
                raise SpaceRefused(f"No {what} {', '.join(missing)}")

    def check_folder(self, share: Share, before: Share | None, config: Shares) -> None:
        """A folder of its own is there, of no other space and not
        OmniaCLI's; a space keeps the folder it was made with."""
        if before is not None:
            if share.own_folder != before.own_folder:
                raise SpaceRefused("A space keeps its folder: make another space for another folder")
            return
        if not share.own_folder:
            return
        folder, settings = Path(share.own_folder).resolve(), self.settings
        if not folder.is_dir():
            raise SpaceRefused(f"There is no folder {share.own_folder}")
        taken = {n: config.path(n) for n in config.shares}
        for whose, other in (*((f"the space {n}", p) for n, p in taken.items()), ("the spaces", config.folder),
                             *(("OmniaCLI", p) for p in (settings.vm_shares_file.parent, settings.jobs_dir,
                                                         settings.backup_dir, settings.builds_dir) if p)):
            other = Path(other).resolve()
            if folder == other or other in folder.parents or folder in other.parents:
                raise SpaceRefused(f"{share.own_folder} is of {whose} ({other}): a space has a folder of its own")

    async def save(self, original: str, share: Share) -> None:
        """A new space, or one changed (original: its name before)."""
        async with self.lock:
            config, name = self.load(), share.name
            if original and original not in config.shares:
                raise SpaceRefused(f"No shared space {original}", 404)
            if name != original and name in config.shares:
                raise SpaceRefused(f"A shared space named {name} already exists")
            if original and self.jobs.is_busy(self.key(original)):
                raise SpaceRefused(f"A job works on {original}: change it when it ends")
            self.check(share, config.shares.get(original))
            self.check_folder(share, config.shares.get(original), config)
            kept = {n: s for n, s in config.shares.items() if n != original}
            vmshares.check_letters({**kept, name: share})
            if original and original != name:
                used = self.recipes(original)
                if used:
                    raise SpaceRefused(f"{original} is named by {', '.join(used)}: it keeps its name")
                if not share.own_folder:
                    old, new = config.path(original), config.path(name)
                    if new.exists():
                        raise SpaceRefused(f"{new} exists already: the space cannot take that name")
                    if old.exists():
                        await asyncio.to_thread(old.rename, new)
                await asyncio.to_thread(sharesync.move_state, self.state_dir, original, name)
            config.shares = {**kept, name: share}
            await asyncio.to_thread(self._write, config)

    async def delete(self, name: str) -> Path:
        """Taken off OmniaCLI and its machines (at their next start): its
        folder, given back, and its files stay."""
        async with self.lock:
            config = self.load()
            if name not in config.shares:
                raise SpaceRefused(f"No shared space {name}", 404)
            if self.jobs.is_busy(self.key(name)):
                raise SpaceRefused(f"A job works on {name}: remove it when it ends")
            folder = config.path(name)
            del config.shares[name]
            await asyncio.to_thread(vmshares.save, self.settings.vm_shares_file, config)
        await asyncio.to_thread(sharesync.drop_state, self.state_dir, name)
        return folder

    async def follow(self, change: Callable[[Share], None]) -> None:
        """change(share) on every space: a machine renamed, a user gone. The
        caller holds the lock when the machines change too."""
        try:
            config = self.load()
        except ConfigError:
            return  # it names nobody until it can be read again
        before = {n: s.to_dict() for n, s in config.shares.items()}
        for share in config.shares.values():
            change(share)
        if {n: s.to_dict() for n, s in config.shares.items()} != before:
            await asyncio.to_thread(vmshares.save, self.settings.vm_shares_file, config)

    async def machine_renamed(self, old: str, new: str) -> None:
        """new "": the machine is taken off OmniaCLI."""
        def change(share: Share) -> None:
            if share.machines and old in share.machines:
                given = share.machines.pop(old)
                if new:
                    share.machines[new] = given
        await self.follow(change)

    async def user_gone(self, name: str) -> None:
        async with self.lock:
            await self.follow(lambda share: share.users.pop(name, None))

    # --- its room -----------------------------------------------------------------

    def room(self, share: Share, more: int, folder: Path) -> str:
        """Why more bytes do not fit in it; "": they do."""
        free = shutil.disk_usage(folder).free
        if free - more < puller.MIN_FREE:
            return f"{free >> 20} MiB free here, not enough"
        if share.limit_gb:
            used = tree_size(self.load().path(share.name))
            if used + more > share.limit_gb << 30:
                return f"the shared space {share.name} holds {used >> 20} MiB of its {share.limit_gb} GB, not enough"
        return ""

    # --- the sync with a linked OmniaCLI -------------------------------------------

    @staticmethod
    def key(name: str) -> str:
        """What a job on the space holds."""
        return f"share/{name}"

    def links(self, name: str, link: str = "") -> list[LinkTarget]:
        """The links the space is synced with, or the one asked."""
        share = self.share(name)
        names = [link] if link else share.links
        if share.scope != "linked" or not names or any(n not in share.links for n in names):
            raise SpaceRefused(f"The shared space {name} is not synced with {link or 'any link'}")
        missing = [n for n in names if n not in self.settings.link_targets]
        if missing:
            raise SpaceRefused(f"No link {', '.join(missing)}")
        return [self.settings.link_targets[n] for n in names]

    async def join(self, name: str, machine: str = "") -> dict:
        """A linked OmniaCLI syncs with the space name: made when missing,
        seen by the machine it is about to give a command to, and by nobody
        else until an admin here says so. {created, machine: whether that
        machine sees it}."""
        async with self.lock:
            config, created = self.load(), False
            if name not in config.shares:
                share = vmshares.parse_share(name, {"scope": "linked", "machines": {
                    machine: {"access": WRITE}} if machine in self.machines() else {}})
                config.shares[name] = share
                await asyncio.to_thread(self._write, config)
                created = True
            share = config.shares[name]
            if share.scope != "linked":
                # its machines' own: never written by another OmniaCLI unasked
                raise SpaceRefused(f"its shared space {name} is local (its own machines only): set it synced "
                                   "on that OmniaCLI to sync it", 409)
            return {"created": created, "machine": machine in self.seen_by(share)}

    async def sync(self, job: Job, name: str, link: LinkTarget, user: str, under: str = "",
                   machine: str = "") -> "sharesync.Summary":
        """machine: the one there a command goes to after it."""
        lock = self._syncing.setdefault((name, link.name), asyncio.Lock())
        if lock.locked():
            job.log(f"--- the shared space {name} is being synced with {link.name}: waiting for it")
        async with lock:
            try:
                share, root = self.share(name), self.root(name)
            except SpaceRefused as exc:
                raise JobFailed(str(exc)) from None
            return await sharesync.sync(
                job, self.clients.client(link), link, link_headers(link, user, "admin"), name, root,
                self.state(name), under, direction=share.direction(link.name), machine=machine,
                room=lambda more: self.room(share, more, root))

    def sync_job(self, name: str, link: LinkTarget, source: str, user: str, under: str = "",
                 wrap: Callable = lambda what: what) -> Job:
        """A job: the space (its folder under) synced with the link."""
        async def action(job):
            summary = await self.sync(job, name, link, user, under)
            job.result = {**(job.result or {}), "sync": {"link": link.name, "sent": summary.sent,
                                                         "received": summary.received,
                                                         "conflicts": summary.conflicts}}
            job.log(f"--- {summary.text()}")
            if summary.errors:
                raise JobFailed(f"{len(summary.errors)} files not synced: {'; '.join(summary.errors[:3])}"
                                + (" ..." if len(summary.errors) > 3 else ""))
        where = f" ({under})" if under else ""
        return self.jobs.submit(f"Sync the shared space {name}{where} with {link.name}",
                                [self.key(name), f"link/{link.name}/{self.key(name)}"], source, wrap(action),
                                kind="share")

    async def listed(self, name: str, under: str = "", depth: int | None = None) -> dict:
        """The files of the space, as a sync sees them."""
        root, state = self.root(name), self.state(name)

        def read():
            cache = state.hashes()
            found = sharesync.manifest(root, cache, under, depth)
            cache.save()
            return found
        return await asyncio.to_thread(read)

    async def would_sync(self, name: str, link: LinkTarget, user: str, under: str = "") -> dict[str, list[str]] | None:
        """{status: the files} of a sync now, nothing changed; None: the
        space is not there yet."""
        here = (await self.listed(name, under))["files"]
        there = await sharesync.remote_manifest(self.clients.client(link), link, link_headers(link, user, "admin"),
                                                name, under, missing_ok=True)
        kept, out = self.state(name).link(link.name), {}
        for rel in sorted(set(here) | set((there or {}).get("files") or {})):
            one, other = here.get(rel), ((there or {}).get("files") or {}).get(rel)
            status = sharesync.classify(one and one["sha256"], other and other["sha256"], kept.files.get(rel))
            out.setdefault(status, []).append(rel)
        return {**out, "": [""]} if there is None else out

    # --- its files, from a space to another ------------------------------------------

    def plan_copy(self, source: str, path: str, dest: str, folder: str) -> CopyPlan:
        """The file or the folder path of source into the folder of dest."""
        names = sharefiles.parts(path)
        root = self.root(source)
        start = sharesync.real_folder(root, "/".join(names[:-1])) if names else root
        start = start / names[-1] if start is not None and names else start
        if start is None or start.is_symlink() or not start.exists():
            raise SpaceRefused(f"No {path} in {source}", 404)
        into, there = "/".join(sharefiles.parts(folder)), self.root(dest)
        plan = CopyPlan()
        if start.is_dir():
            found = [Path(top) / n for top, _, files in os.walk(start) for n in files]
            # a folder keeps its name; the whole space gives what it holds
            pairs = [("/".join([*names[-1:], *f.relative_to(start).parts]), f) for f in sorted(found)]
        else:
            pairs = [(names[-1], start)]
        for rel, file in pairs:
            if file.is_symlink() or not file.is_file() or sharesync.PART_FILE.fullmatch(file.name):
                continue
            rel = f"{into}/{rel}" if into else rel
            other = there.joinpath(*rel.split("/"))
            if other.is_symlink() or other.exists():
                if other.is_symlink() or not other.is_file():
                    raise SpaceRefused(f"{rel} is a folder or a link in {dest}", 409)
                if other.stat().st_size == file.stat().st_size and \
                        sharesync.file_sha256(other) == sharesync.file_sha256(file):
                    plan.same += 1
                    continue
                plan.different.append(rel)
            plan.files.append((rel, file))
            plan.size += file.stat().st_size
        return plan

    def copy(self, job: Job, plan: CopyPlan, dest: str) -> list[str]:
        """Each file whole or not at all; the paths written."""
        root, done = self.root(dest), []
        for rel, file in plan.files:
            target = sharesync.target(root, rel)
            handle, part = tempfile.mkstemp(dir=target.parent, prefix=".", suffix=".part")
            os.close(handle)
            try:
                shutil.copy2(file, part)
                os.replace(part, target)
            finally:
                Path(part).unlink(missing_ok=True)
            job.log(f"→ {dest}/{rel}")
            done.append(rel)
        return done
