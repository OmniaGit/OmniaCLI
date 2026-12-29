# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A shared space (vmshares.py) synced with the space of the same name on
a linked OmniaCLI, both ways, through the link.

The OmniaCLI that syncs (its space names the link) is the master; the other
one makes the space when it does not have it yet. Only new and updated files
travel: nothing is ever deleted, a file deleted on one side stays on the
other. Which side changed a file is told by the file as it was at the last
sync (its sha256, kept here per space and link), never by the clocks of the
two computers. A file changed on both sides since then (or on both before a
first sync): the master's wins, and the other side's copy comes here next to
it as <name>.remote-YYYYMMDD-HHMMSS, to compare.

What is not synced: symbolic links and what they lead to (an admin's link
to a big folder of this computer is not sent anywhere), the copies of a
conflict (they stay where they are made) and the .part files of a transfer.
Empty folders are not made on the other side.

A file is sent with the sha256 it had when listed and the one the other side
had (expect): the other side writes it only when both still hold, so a file
changed during a sync is left for the next one.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import httpx

from .config import LinkTarget
from .jobs import Job, JobFailed
from .links import describe_error
from .sharefiles import FileRefused, parts

CHUNK = 1 << 20


class LinkDown(JobFailed):
    """The linked OmniaCLI does not answer: nothing it said, nothing refused."""


def _failed(link: LinkTarget, exc: httpx.HTTPError) -> JobFailed:
    kind = LinkDown if isinstance(exc, httpx.TransportError) else JobFailed
    return kind(f"{link.name}: {describe_error(exc)}")


# a file's copy of a conflict: <name>.remote-YYYYMMDD-HHMMSS[-n]
CONFLICT_COPY = re.compile(r".+\.remote-\d{8}-\d{6}(-\d+)?")
# what a transfer writes before its file is whole (shell.save_drop and here)
PART_FILE = re.compile(r"\..*\.part")
# a manifest of a big space is hashed there before it answers
MANIFEST_TIMEOUT = 1800.0
# the status of a folder in the file explorer: it waits for less
STATUS_TIMEOUT = 20.0
# a file sent: its bytes may take long, a pause of the other side less
TRANSFER_TIMEOUT = httpx.Timeout(600.0, connect=10.0)
# the state is written every so many files, so a stopped sync keeps most
SAVE_EVERY = 50

# a file's status, here against there
SAME, SEND, RECEIVE, CONFLICT, HERE, THERE = "same", "send", "receive", "conflict", "here", "there"


class SyncSkipped(Exception):
    """A file this sync leaves for the next one, and why."""


def skipped(name: str) -> bool:
    return bool(CONFLICT_COPY.fullmatch(name) or PART_FILE.fullmatch(name))


# --- the files of a space and their hashes ------------------------------


class HashCache:
    """The sha256 of the files of a space, kept by path with the size, the
    mtime and the inode they were read at: a file that did not change is not
    read again."""

    def __init__(self, path: Path):
        self.path = path
        self.entries: dict[str, list] = {}
        self.changed = False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.entries = {k: v for k, v in data.items() if isinstance(v, list) and len(v) == 4}
        except (OSError, ValueError):
            pass

    def sha256(self, rel: str, full: Path, st: os.stat_result) -> str:
        known = self.entries.get(rel)
        key = [st.st_size, st.st_mtime_ns, st.st_ino]
        if known and known[:3] == key:
            return known[3]
        digest = file_sha256(full)
        self.entries[rel] = [*key, digest]
        self.changed = True
        return digest

    def keep_only(self, seen: set[str], under: str = "") -> None:
        """Forget the files under (a folder, "" the space) that are gone."""
        for rel in [r for r in self.entries if r not in seen and inside(r, under)]:
            del self.entries[rel]
            self.changed = True

    def save(self) -> None:
        if self.changed:
            write_json(self.path, self.entries)
            self.changed = False


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def inside(rel: str, under: str) -> bool:
    return not under or rel == under or rel.startswith(under + "/")


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def real_folder(root: Path, rel: str) -> Path | None:
    """The folder rel of the space, None when it is not there or a part of it
    is a symbolic link (not synced); FileRefused for a path that climbs."""
    here = root
    for part in parts(rel):
        here = here / part
        try:
            st = os.lstat(here)
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(st.st_mode):
            return None
    return here


def manifest(root: Path, cache: HashCache, under: str = "", depth: int | None = None) -> dict:
    """The files of the space under the folder under (all its tree, or
    depth levels of it): {files: {path: {size, mtime, sha256}}, dirs:
    [path]}; symbolic links and skipped() names left out. The cache learns
    the hashes and forgets the files gone."""
    files: dict[str, dict] = {}
    dirs: list[str] = []
    start = real_folder(root, under)
    if start is None:
        return {"files": files, "dirs": dirs}
    base = "/".join(parts(under))
    todo = [(start, base, 1)]
    seen: set[str] = set()
    while todo:
        folder, rel_folder, level = todo.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            if skipped(entry.name):
                continue
            rel = f"{rel_folder}/{entry.name}" if rel_folder else entry.name
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                dirs.append(rel)
                if depth is None or level < depth:
                    todo.append((Path(entry.path), rel, level + 1))
            elif stat.S_ISREG(st.st_mode):
                try:
                    digest = cache.sha256(rel, Path(entry.path), st)
                except OSError:
                    continue
                seen.add(rel)
                files[rel] = {"size": st.st_size, "mtime": st.st_mtime, "sha256": digest}
    if depth is None:
        cache.keep_only(seen, base)
    return {"files": files, "dirs": sorted(dirs)}


def classify(here: str | None, there: str | None, base: str | None) -> str:
    """A file's status from its sha256 here, there and at the last sync
    (None: not there)."""
    if here and there:
        if here == there:
            return SAME
        if base == there:
            return SEND
        if base == here:
            return RECEIVE
        return CONFLICT
    if here:
        # as it was synced: deleted there, it stays deleted there
        return HERE if base == here else SEND
    if there:
        return THERE if base == there else RECEIVE
    return SAME


def conflict_name(rel: str, when: datetime.datetime, taken) -> str:
    stamp = when.strftime("%Y%m%d-%H%M%S")
    for n in range(1000):
        name = f"{rel}.remote-{stamp}" + (f"-{n}" if n else "")
        if not taken(name):
            return name
    raise SyncSkipped("too many copies of its conflict")


# --- what this OmniaCLI keeps of its syncs ------------------------------


@dataclass
class LinkState:
    """The sync of a space with a link, kept here: each file's sha256 at its
    last sync, and how the last sync went."""
    path: Path
    files: dict[str, str] = field(default_factory=dict)
    last: dict = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "LinkState":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls(path)
        files = data.get("files") if isinstance(data, dict) else None
        last = data.get("last") if isinstance(data, dict) else None
        return cls(path, files if isinstance(files, dict) else {}, last if isinstance(last, dict) else {})

    def save(self) -> None:
        write_json(self.path, {"files": self.files, "last": self.last})


class SpaceState:
    """The folder of a space's sync state (state_dir/<space>): its hashes,
    one file per link it syncs with, and the links that synced with it."""

    def __init__(self, state_dir: Path, space: str):
        self.folder = state_dir / space

    def hashes(self) -> HashCache:
        return HashCache(self.folder / "hashes.json")

    def link(self, name: str) -> LinkState:
        return LinkState.load(self.folder / "links" / f"{name}.json")

    def by(self) -> dict:
        """The linked OmniaCLIs that synced with this space: {link: last}."""
        try:
            data = json.loads((self.folder / "synced-by.json").read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def record_by(self, link: str, last: dict) -> None:
        data = self.by()
        data[link] = last
        write_json(self.folder / "synced-by.json", data)


def move_state(state_dir: Path, old: str, new: str) -> None:
    """A space renamed: its sync state follows it."""
    if (state_dir / old).exists() and not (state_dir / new).exists():
        (state_dir / old).rename(state_dir / new)


def drop_state(state_dir: Path, space: str) -> None:
    shutil.rmtree(state_dir / space, ignore_errors=True)


# --- a file written into a space (a sync's, on either side) -------------


def target(root: Path, rel: str) -> Path:
    """Where the file rel goes: its folders made (none may be a symbolic
    link, nor a file), refused when rel itself is a folder or a link."""
    names = parts(rel)
    if not names:
        raise FileRefused("No file")
    here = root
    for part in names[:-1]:
        here = here / part
        try:
            st = os.lstat(here)
        except FileNotFoundError:
            here.mkdir()
            continue
        if stat.S_ISLNK(st.st_mode):
            raise FileRefused(f"{rel}: a folder of its path is a symbolic link here", 409)
        if not stat.S_ISDIR(st.st_mode):
            raise FileRefused(f"{rel}: a folder of its path is a file here", 409)
    dest = here / names[-1]
    try:
        st = os.lstat(dest)
    except FileNotFoundError:
        return dest
    if not stat.S_ISREG(st.st_mode):
        raise FileRefused(f"{rel}: a folder or a link has that name here", 409)
    return dest


def current_sha256(root: Path, rel: str, cache: HashCache | None = None) -> str:
    """The file's sha256 now, "" when there is none (a regular file only)."""
    full = root.joinpath(*parts(rel))
    try:
        st = os.lstat(full)
    except FileNotFoundError:
        return ""
    if not stat.S_ISREG(st.st_mode):
        return "?"
    return cache.sha256(rel, full, st) if cache else file_sha256(full)


class Receiving:
    """A file being written into a space: a .part file next to it, its
    sha256 checked, then put in place when the file there is still the one
    expected ("" for none)."""

    def __init__(self, root: Path, rel: str, sha256: str, expect: str, mtime: float | None):
        self.root, self.rel, self.sha256, self.expect, self.mtime = root, rel, sha256, expect, mtime
        self.dest = target(root, rel)
        handle, part = tempfile.mkstemp(dir=self.dest.parent, prefix=".", suffix=".part")
        self.part = Path(part)
        self.out = os.fdopen(handle, "wb")
        self.digest = hashlib.sha256()
        self.size = 0

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        self.digest.update(chunk)
        self.out.write(chunk)

    def finish(self, cache: HashCache | None = None) -> Path:
        try:
            self.out.close()
            if self.digest.hexdigest() != self.sha256:
                raise SyncSkipped("it changed while it was sent")
            now = current_sha256(self.root, self.rel, cache)
            if now != self.expect:
                raise SyncSkipped("it changed here while it was sent")
            if self.mtime is not None:
                os.utime(self.part, (self.mtime, self.mtime))
            if self.dest.exists():
                # the file there keeps its permissions (a script stays executable)
                os.chmod(self.part, stat.S_IMODE(os.stat(self.dest).st_mode))
            else:
                os.chmod(self.part, 0o664 & ~_umask())
            os.replace(self.part, self.dest)
            return self.dest
        finally:
            self.abort()

    def abort(self) -> None:
        if not self.out.closed:
            self.out.close()
        self.part.unlink(missing_ok=True)


def _umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


# --- the sync, run here (the master) -------------------------------------


@dataclass
class Summary:
    sent: int = 0
    received: int = 0
    conflicts: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    only_here: int = 0
    only_there: int = 0
    # what the direction of the sync leaves where it is
    held: int = 0

    def text(self) -> str:
        out = f"{self.sent} sent, {self.received} received, {len(self.conflicts)} conflicts"
        if self.errors:
            out += f", {len(self.errors)} not synced"
        if self.held:
            out += f", {self.held} left as they are (the sync goes one way)"
        return out


def space_url(space: str) -> str:
    return f"/api/vm-shares/{quote(space, safe='')}/sync"


async def _answer(link: LinkTarget, resp: httpx.Response, what: str) -> dict:
    from .linkcopy import refused
    if resp.status_code != 200:
        raise refused(link, resp, what, needs="admin")
    return resp.json()


async def remote_manifest(client: httpx.AsyncClient, link: LinkTarget, headers: dict, space: str,
                          under: str = "", depth: int | None = None,
                          timeout: float = MANIFEST_TIMEOUT, missing_ok: bool = False) -> dict | None:
    """The files of the space there (manifest()); missing_ok: None when
    it has no such space."""
    params = {"path": under, **({"depth": str(depth)} if depth else {})}
    try:
        resp = await client.get(f"{space_url(space)}/manifest", params=params, headers=headers,
                                timeout=httpx.Timeout(timeout, connect=10.0))
    except httpx.HTTPError as exc:
        raise _failed(link, exc) from exc
    if missing_ok and resp.status_code == 404:
        return None
    return await _answer(link, resp, f"the files of the shared space {space}")


async def _push(client, link, headers, space, root: Path, rel: str, sha256: str, expect: str,
                mtime: float) -> None:
    full = root.joinpath(*parts(rel))

    async def body():
        with open(full, "rb") as fh:
            while chunk := await asyncio.to_thread(fh.read, CHUNK):
                yield chunk

    try:
        resp = await client.post(f"{space_url(space)}/put", headers={**headers,
                                 "Content-Type": "application/octet-stream"}, content=body(),
                                 params={"path": rel, "sha256": sha256, "expect": expect, "mtime": repr(mtime)},
                                 timeout=TRANSFER_TIMEOUT)
    except OSError as exc:
        raise SyncSkipped(f"cannot read it: {exc.strerror or exc}") from exc
    except httpx.HTTPError as exc:
        raise _failed(link, exc) from exc
    if resp.status_code == 409:
        raise SyncSkipped(f"{link.name}: {_said(resp)}")
    await _answer(link, resp, f"{rel} of the shared space {space}")


async def _pull(client, link, headers, space, root: Path, rel: str, into: str, sha256: str, expect: str,
                mtime: float, cache: HashCache) -> None:
    try:
        receiving = Receiving(root, into, sha256, expect, mtime)
    except FileRefused as exc:
        raise SyncSkipped(str(exc)) from None
    try:
        async with client.stream("GET", f"{space_url(space)}/get", params={"path": rel}, headers=headers,
                                 timeout=TRANSFER_TIMEOUT) as resp:
            if resp.status_code == 404:
                raise SyncSkipped(f"it is no longer on {link.name}")
            if resp.status_code != 200:
                await resp.aread()
                await _answer(link, resp, f"{rel} of the shared space {space}")
            async for chunk in resp.aiter_bytes(CHUNK):
                await asyncio.to_thread(receiving.write, chunk)
        await asyncio.to_thread(receiving.finish, cache)
    except httpx.HTTPError as exc:
        raise _failed(link, exc) from exc
    finally:
        receiving.abort()


def _said(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        return str(data.get("error") or data.get("detail") or "")
    except ValueError:
        return resp.text[:200]


async def sync(job: Job, client: httpx.AsyncClient, link: LinkTarget, headers: dict, space: str, root: Path,
               state: SpaceState, under: str = "", now=None, direction: str = "both", machine: str = "",
               room=lambda more: "") -> Summary:
    """Sync the space (its folder under, "" all of it) with the link: the
    space made there first when missing. Returns what was done; each file
    that could not be synced is in its errors, the others are done.
    direction: send or receive only what goes that way; a file changed on
    both sides leaves both versions here all the same. machine: one there
    that a command is about to use. room(bytes): why they do not fit here."""
    now = now or datetime.datetime.now
    try:
        resp = await client.post(f"{space_url(space)}/join", headers=headers,
                                 params={"machine": machine} if machine else {})
    except httpx.HTTPError as exc:
        raise _failed(link, exc) from exc
    joined = await _answer(link, resp, f"the shared space {space}")
    if joined.get("created"):
        job.log(f"--- {link.name} had no shared space {space}: made there"
                + ("" if machine else ", no machine nor user there sees it until its admin says so"))
    if machine and joined.get("machine") is False:
        job.log(f"WARNING: {machine} on {link.name} does not see the shared space {space}: "
                f"an admin of {link.name} gives it the access")
    cache = state.hashes()
    job.log(f"--- the files here{f' under {under}' if under else ''}")
    local = await asyncio.to_thread(manifest, root, cache, under)
    await asyncio.to_thread(cache.save)
    job.log(f"--- the files on {link.name}")
    remote = await remote_manifest(client, link, headers, space, under) or {}
    here_files, there_files = local["files"], remote.get("files") or {}
    for rel in there_files:
        parts(rel)  # a path that climbs: FileRefused, the sync stops
    kept = state.link(link.name)
    summary = Summary()
    done = 0
    started = time.time()
    try:
        for rel in sorted(set(here_files) | set(there_files) | {r for r in kept.files if inside(r, under)}):
            here, there = here_files.get(rel), there_files.get(rel)
            base = kept.files.get(rel)
            status = classify(here and here["sha256"], there and there["sha256"], base)
            try:
                if status == SAME:
                    if here:
                        kept.files[rel] = here["sha256"]
                    else:
                        kept.files.pop(rel, None)
                    continue
                if status == HERE:
                    summary.only_here += 1
                    continue
                if status == THERE:
                    summary.only_there += 1
                    continue
                if (status == SEND and direction == "receive") or (status == RECEIVE and direction == "send"):
                    summary.held += 1
                    continue
                if status in (RECEIVE, CONFLICT):
                    why = room(there["size"])
                    if why:
                        raise SyncSkipped(why)
                if status == SEND:
                    job.log(f"→ {rel}")
                    await _push(client, link, headers, space, root, rel, here["sha256"],
                                there["sha256"] if there else "", here["mtime"])
                    kept.files[rel] = here["sha256"]
                    summary.sent += 1
                elif status == RECEIVE:
                    job.log(f"← {rel}")
                    await _pull(client, link, headers, space, root, rel, rel, there["sha256"],
                                here["sha256"] if here else "", there["mtime"], cache)
                    kept.files[rel] = there["sha256"]
                    summary.received += 1
                elif direction == "receive":
                    copy = conflict_name(rel, now(), lambda name: os.path.lexists(root.joinpath(*parts(name))))
                    job.log(f"⚠ {rel}: changed here and on {link.name}: this one stays, not sent, "
                            f"the one of {link.name} comes as {copy.rsplit('/', 1)[-1]}")
                    await _pull(client, link, headers, space, root, rel, copy, there["sha256"], "",
                                there["mtime"], cache)
                    kept.files[rel] = there["sha256"]
                    summary.conflicts.append(copy)
                    summary.received += 1
                else:
                    copy = conflict_name(rel, now(), lambda name: os.path.lexists(root.joinpath(*parts(name))))
                    job.log(f"⚠ {rel}: changed here and on {link.name}: this one is kept and sent, "
                            f"the one of {link.name} comes as {copy.rsplit('/', 1)[-1]}")
                    await _pull(client, link, headers, space, root, rel, copy, there["sha256"], "",
                                there["mtime"], cache)
                    await _push(client, link, headers, space, root, rel, here["sha256"], there["sha256"],
                                here["mtime"])
                    kept.files[rel] = here["sha256"]
                    summary.conflicts.append(copy)
                    summary.sent += 1
            except (SyncSkipped, FileRefused) as exc:
                job.log(f"SKIPPED {rel}: {exc}")
                summary.errors.append(f"{rel}: {exc}")
            done += 1
            if done % SAVE_EVERY == 0:
                await asyncio.to_thread(kept.save)
    finally:
        kept.last = {"when": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                     "under": under, "sent": summary.sent, "received": summary.received,
                     "conflicts": summary.conflicts[-20:], "errors": summary.errors[-20:],
                     "only_here": summary.only_here, "only_there": summary.only_there,
                     "seconds": round(time.time() - started, 1), "job": job.id}
        await asyncio.to_thread(kept.save)
        await asyncio.to_thread(cache.save)
    try:
        await client.post(f"{space_url(space)}/done", headers=headers, json={
            "under": under, "sent": summary.received, "received": summary.sent,
            "conflicts": len(summary.conflicts), "errors": len(summary.errors)})
    except httpx.HTTPError as exc:
        job.log(f"{link.name} was not told the sync ended: {describe_error(exc)}")
    return summary


def folder_status(local: dict, remote: dict | None, kept: LinkState, under: str) -> dict:
    """The status of each entry of the folder under (depth 1 manifests),
    against one link: {name: status} for files; the entries there only, as
    the file explorer lists them."""
    prefix = f"{under}/" if under else ""
    here_files, there_files = local["files"], (remote or {}).get("files") or {}
    out, only_there = {}, []
    for rel in sorted(set(here_files) | set(there_files)):
        here, there = here_files.get(rel), there_files.get(rel)
        status = classify(here and here["sha256"], there and there["sha256"], kept.files.get(rel))
        name = rel[len(prefix):]
        out[name] = status
        if not here:
            only_there.append({"name": name, "kind": "file", "size": there["size"],
                               "modified": datetime.datetime.fromtimestamp(
                                   there["mtime"], datetime.timezone.utc).isoformat(timespec="seconds")})
    here_dirs = set(local["dirs"])
    for rel in (remote or {}).get("dirs") or []:
        if rel not in here_dirs:
            only_there.append({"name": rel[len(prefix):], "kind": "dir", "size": 0, "modified": ""})
            # a folder the last sync knew files of: deleted here; else new there
            # (what it holds is not listed: its files may differ)
            out[rel[len(prefix):]] = THERE if any(inside(k, rel) for k in kept.files) else RECEIVE
    return {"status": out, "only_there": only_there}


def resolve(root: Path, rel: str, keep: str) -> str:
    """A conflict decided, given its copy rel (<file>.remote-...): keep
    "here" deletes the copy; "remote" puts it in the file's place (the next
    sync sends it). The file's path."""
    names = parts(rel)
    if not names or not CONFLICT_COPY.fullmatch(names[-1]):
        raise FileRefused(f"{rel} is not the copy of a conflict")
    if keep not in ("here", "remote"):
        raise FileRefused("Keep here or remote")
    original = re.sub(r"\.remote-\d{8}-\d{6}(-\d+)?$", "", names[-1])
    folder = real_folder(root, "/".join(names[:-1]))
    copy = folder / names[-1] if folder is not None else None
    if copy is None or not copy.is_file() or copy.is_symlink():
        raise FileRefused(f"No file {rel}", 404)
    if keep == "here":
        copy.unlink()
    else:
        dest = folder / original
        if dest.is_symlink() or dest.is_dir():
            raise FileRefused(f"{original} is a folder or a link: it cannot be replaced", 409)
        if dest.exists():
            os.chmod(copy, stat.S_IMODE(os.stat(dest).st_mode))
        os.replace(copy, dest)
    return "/".join([*names[:-1], original])
