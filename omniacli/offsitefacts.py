# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The facts of an off-site copy and the machine that made it (AD-016 §16.3, slice 3).

- **The machine's id**: a random id, stable, kept in the machine's state (IDENTITY, mode 600, removed by the purge),
  with the moment this machine began writing facts (facts_since). It does not change with the machine's name: two
  machines with a server of the same name copying to the same folder of a destination tell their copies apart by it.
  It is never in clear in the destination (the folder shows in a customer's Dropbox): only inside the facts.
- **The facts** are a file beside the copy, <copy>.ocpf + FACTS, encrypted with the destination's key (its own context:
  a facts file renamed to a copy does not decrypt as one), written AFTER the copy: a copy is present only with its
  facts (constraint 3). Their name does not end in .ocpf: the release before counts no facts file as a copy.
  They hold the machine's id, server, role, workspace, kind, the moment of the backup, its SHA-256 and size, and what
  dumpinfo reads of the dump (Odoo's version, the database, the installed modules, whether it has the attachments).
- **A copy without facts** is an upload interrupted, unless it was born before this machine wrote facts (LEGACY): those
  are the copies of the release before, told by the moment in their name.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import secrets
import tempfile
from pathlib import Path

from . import destinations, dumpinfo, pullcrypto
from .jobs import Job, JobFailed

IDENTITY = "machine-id.json"
# the facts of a copy: the copy's name and this (never ending in destinations.SUFFIX)
FACTS = ".facts"
# their files' keys are derived with their own context: a facts file is never read as a copy, nor a copy as facts
CONTEXT = "remote backup facts"
FORMAT = 1
# a facts file is a few KB (the installed modules): a bigger one is not read
MAX_FACTS = 4 << 20


class Unreadable(JobFailed):
    """Facts that do not open with the destination's key (never this machine's: its own open with it, so another
    machine's sharing the folder with another key), or that are not the ones of their copy (bound)."""


class IdentityError(Exception):
    """The machine's id is there but cannot be read: never replaced by a new one (every copy made before would become
    another machine's, kept for good); the copies and the rotation stop with the reason until it is mended."""


ID = re.compile(r"[0-9a-f]{32}")


def identity(state_dir: Path) -> dict:
    """{id, facts_since, also} of this machine, made the first time (mode 600). also: ids of before this machine
    takes as its own, written there by hand (a machine installed again whose copies carry its id of before: README,
    «The facts of each copy»). IdentityError when the file is there and is not one: it is never written again."""
    path = state_dir / IDENTITY
    if path.exists() or path.is_symlink():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise IdentityError(f"{path} cannot be read ({exc}): this machine's id is not replaced; mend the file "
                                "or move it away for a new id") from None
        if not isinstance(data, dict) or not ID.fullmatch(str(data.get("id") or "")):
            raise IdentityError(f"{path} holds no id of 32 hex characters: this machine's id is not replaced; mend "
                                "the file or move it away for a new id")
        also = data.get("also") if isinstance(data.get("also"), list) else []
        return {"id": data["id"], "facts_since": str(data.get("facts_since") or ""),
                "also": [str(a) for a in also if ID.fullmatch(str(a)) and a != data["id"]]}
    data = {"id": secrets.token_hex(16), "facts_since": destinations.now()}
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    try:
        # never over a file that came meanwhile
        os.link(tmp, path)
    except FileExistsError:
        return identity(state_dir)
    finally:
        tmp.unlink(missing_ok=True)
    return {**data, "also": []}


def is_facts(name: str) -> bool:
    return name.endswith(destinations.SUFFIX + FACTS)


def facts_name(copy: str) -> str:
    return copy + FACTS


def born(name: str, modified: str = "") -> str:
    """When the backup of a copy was made: the stamp in its name, else the destination's time."""
    return destinations.copy_time(name, modified)


def legacy(name: str, modified: str, facts_since: str) -> bool:
    """A copy without facts born before this machine wrote facts: one of the release before, present."""
    when = born(name, modified)
    return bool(when) and bool(facts_since) and when < facts_since


def of_backup(machine: str, instance, workspace: str, path: Path, sha256: str, kind: str) -> dict:
    """The facts of the backup at path (read here, from the dump: dumpinfo; what cannot be read is left out)."""
    stat = path.stat()
    facts = {"format": FORMAT, "machine": machine, "server": instance.server, "role": instance.role,
             "workspace": workspace, "kind": kind, "file": path.name,
             "time": born(path.name, "") or datetime.datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
             "sha256": sha256, "size": stat.st_size, "copied": destinations.now()}
    try:
        found = dumpinfo.read(path)
    except (dumpinfo.DumpError, OSError, ValueError):
        found = None
    if found:
        # unpacked, dump and extensions: the room and pgvector of a plan made from the facts on another machine
        # (AD-016 §16.6, slice 6), as restore_new reads them from the dump
        facts.update(odoo=str(found.get("version") or "") or None, major=found.get("major"), series=found.get("series"),
                     database=found.get("database"), modules=found.get("modules"), filestore=found.get("filestore"),
                     unpacked=found.get("size"), dump=found.get("kind"), extensions=found.get("extensions") or [])
    return facts


async def put(job: Job, dest: destinations.Destination, folder: str, copy: str, facts: dict, said: str = "") -> None:
    """The facts of copy written beside it, encrypted with the destination's key."""
    key = pullcrypto.parse_key(dest.key)
    with tempfile.TemporaryDirectory(prefix="omniacli-facts-") as tmp:
        plain, sealed = Path(tmp) / "facts.json", Path(tmp) / "facts.sealed"
        plain.write_text(json.dumps(facts, sort_keys=True), encoding="utf-8")
        await asyncio.to_thread(pullcrypto.encrypt_file, key, CONTEXT, plain, sealed)
        job.log(f"--- facts of {copy} to {said or dest.name}")
        try:
            await destinations.rclone(dest, "copyto", "--retries", "3", str(sealed),
                                      destinations.remote(dest, folder, facts_name(copy)))
        except JobFailed as exc:
            raise JobFailed(destinations.hidden(str(exc), dest, said) if said else str(exc)) from None


async def read(dest: destinations.Destination, folder: str, copy: str) -> dict | None:
    """The facts of copy (None: it has none); JobFailed when they cannot be read or opened."""
    with tempfile.TemporaryDirectory(prefix="omniacli-facts-") as tmp:
        sealed, plain = Path(tmp) / "facts.sealed", Path(tmp) / "facts.json"
        try:
            await destinations.rclone(dest, "copyto", destinations.remote(dest, folder, facts_name(copy)),
                                      str(sealed))
        except JobFailed as exc:
            if "not found" in str(exc).lower() or "no such file" in str(exc).lower():
                return None
            raise
        if not sealed.is_file():
            return None
        if sealed.stat().st_size > MAX_FACTS:
            raise JobFailed(f"The facts of {copy} are too big to be facts")
        try:
            await asyncio.to_thread(pullcrypto.decrypt_file, pullcrypto.parse_key(dest.key), CONTEXT, sealed, plain)
            data = json.loads(plain.read_text(encoding="utf-8"))
        except (pullcrypto.PullerCryptoError, ValueError):
            raise Unreadable(f"The facts of {copy} do not open with the key of {dest.name}") from None
    if not isinstance(data, dict):
        return None
    if not bound(data, folder, copy):
        raise Unreadable(f"The facts beside {copy} are of another copy ({str(data.get('file'))[:80]} of "
                         f"{str(data.get('server'))[:40]}/{str(data.get('role'))[:20]}): not its facts")
    return data


def bound(facts: dict, folder: str, copy: str) -> bool:
    """Whether facts are the ones of copy in folder (<server>/<role>): their file and their instance; facts moved or
    copied beside another copy are not its facts."""
    server, _, role = folder.rpartition("/")
    return (str(facts.get("file") or "") + destinations.SUFFIX == copy and str(facts.get("server") or "") == server
            and str(facts.get("role") or "") == role)
