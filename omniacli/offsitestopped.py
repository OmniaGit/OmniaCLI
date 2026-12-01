# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A machine stopped (AD-016 §16.5, slice 5): its copies off site read by the central panel from the destinations it
keeps for it (offsitecentral.Store), and one of them downloaded, decrypted while it arrives.

- **The rows.** When a linked machine does not answer the Backups page, the central panel lists the destinations of
  its snapshot itself, once per destination, all together, LIST_WAIT seconds each, never kept (AD-017 8.4: every
  opening reads again). It takes the folders <server>/<role> of the machine's inventory and the copies that have their
  facts (offsite.copies_in): a row per backup, with «Machine ?» and the pill of each destination holding it. The facts
  are not read for a row: only for a download (and slice 6's plan), and there the machine's id in them must be the
  snapshot's.
- **The download.** The copy read with rclone cat and decrypted chunk by chunk as it comes (pullcrypto.StreamDecryptor),
  never a file on this panel's disk: the facts first (a few KB, in memory), with the key of now, then the superseded
  keys of the same place, the newest first (offsitecentral.keys_for); the key that opens the facts is the copy's. The
  answer says the facts' size; the last chunk goes out only once its SHA-256 and size are the facts': a copy cut short,
  changed or another's ends the connection before its end, and the browser has a download failed, never a whole file.
- **What is said**: names of destinations and kinds to the central panel's admins only; never a setting, a secret, a
  key or a path (said_rows).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

from . import destinations, offsite, offsitecentral, offsitefacts, ops, pullcrypto, sqldump
from .jobs import JobFailed

# what a destination's listing may take, at most (constraint 5): then its row says it does not answer
LIST_WAIT = 5.0
# what a piece of the copy read from rclone is
PIECE = 1 << 20
# the facts of a copy: a few KB, read in memory up to this
MAX_FACTS = offsitefacts.MAX_FACTS


class Refused(Exception):
    """A copy that is not downloaded from here: the message says why (no secret in it)."""


def kept_destinations(record: dict) -> dict[str, destinations.Destination]:
    """The destinations of now of a machine's copy (offsitecentral.Store.load), whole: for this panel's own reads."""
    found = {}
    for name, entry in sorted((record.get("destinations") or {}).items()):
        try:
            found[name] = destinations.parse_destination(name, entry)
        except Exception:  # noqa: BLE001 - a destination kept that is not one any more is left out, never raised
            continue
    return found


@dataclass
class Listing:
    files: dict = field(default_factory=dict)
    error: str = ""


async def _listed(dest: destinations.Destination, wait: float) -> Listing:
    try:
        return Listing(await asyncio.wait_for(offsite.list_all(dest), wait))
    except asyncio.TimeoutError:
        return Listing(error=f"no answer within {wait:g} s")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a destination that cannot be read is its row, never raised
        return Listing(error=hidden(str(exc)[:300] or type(exc).__name__, dest))


async def list_kept(record: dict, wait: float = LIST_WAIT) -> dict[str, Listing]:
    """Every destination of the copy listed once, all together, wait seconds each; nothing kept."""
    dests = kept_destinations(record)
    found = await asyncio.gather(*(_listed(d, wait) for d in dests.values()))
    return dict(zip(dests, found))


def said_rows(record: dict, listings: dict[str, Listing], link: str) -> dict:
    """The rows of a machine stopped, as the central's Backups page, the REST API and MCP say them: per backup its
    instance, file, time, kind, size and the destinations holding it (name, kind); per destination read whether it
    answered. Never a setting, a secret, a key or a path."""
    kept = record.get("destinations") or {}
    inventory = known_folders(record)
    rows: dict[tuple, dict] = {}
    for name, listed in sorted(listings.items()):
        if listed.error:
            continue
        label = destinations.KINDS.get(kept.get(name, {}).get("kind"), ("",))[0]
        for folder, inst in inventory.items():
            # the uploads only in the machine's destinations (never a workspace's: AD-016 §16.8)
            if inst.get("uploaded") and kept.get(name, {}).get("workspace"):
                continue
            for file, copy in offsite.copies_in(listed.files.get(folder) or {}, "").items():
                key = (inst["server"], inst["role"], file)
                row = rows.get(key)
                if row is None:
                    row = rows[key] = {
                        "server": inst["server"], "role": inst["role"], "label": inst.get("label") or inst["server"],
                        "workspace": inst.get("workspace") or "", "version": inst.get("version") or "",
                        "staging": bool(inst.get("staging")), "file": file, "time": copy["time"],
                        "size": copy["size"], "kind": "uploaded" if inst.get("uploaded") else _kind(file),
                        "here": False, "stopped": True,
                        "download": download_path(link, name, inst["server"], inst["role"], file),
                        "can_delete": False, "can_stage": False, "can_instance": False,
                        "places": {"machine": {"present": None}, "offsite": [], "pending": False},
                        **({"uploaded": True} if inst.get("uploaded") else {})}
                row["places"]["offsite"].append({"destination": name, "label": label,
                                                 "workspace": kept.get(name, {}).get("workspace") or "",
                                                 "state": "present", "copied": ""})
    found = sorted(rows.values(), key=lambda r: r["time"], reverse=True)
    return {"rows": found, "count": len(found),
            "destinations": [{"destination": n, "state": "error" if listings[n].error else "ready",
                              "error": listings[n].error} for n in sorted(listings)]}


def known_folders(record: dict) -> dict[str, dict]:
    """The folders of a machine's copies the central panel reads: <server>/<role> of each instance of its inventory,
    and <its uploads folder>/<workspace> of each workspace of it (its uploaded databases, AD-016 §16.8, slice 7: the
    folder is a tag of the machine's id, offsite.uploads_server). A folder of anything else is no copy of that
    machine's."""
    rows = [r for r in record.get("inventory") or [] if isinstance(r, dict) and r.get("server") and r.get("role")]
    found = {f"{r['server']}/{r['role']}": r for r in rows}
    if record.get("machine"):
        server = offsite.uploads_server(str(record["machine"]))
        for ws in sorted({str(r.get("workspace") or "") for r in rows} - {""}):
            found[f"{server}/{ws}"] = {"server": server, "role": ws, "workspace": ws, "label": ws, "uploaded": True}
    return found


def _kind(file: str) -> str:
    # the page's words: scheduled, pre-update, manual
    return {offsite.AUTOMATIC: "scheduled", offsite.PRE_UPDATE: "pre-update"}.get(offsite.kind_of(file), "manual")


def download_path(link: str, destination: str, server: str, role: str, file: str) -> str:
    return f"/offsite-copies/{link}/{destination}/{server}/{role}/{file}"


# --- reading a copy -----------------------------------------------------------------------------------------------

async def cat(dest: destinations.Destination, folder: str, name: str) -> AsyncIterator[bytes]:
    """The bytes of a file of the destination as rclone reads them (rclone cat), never written on this disk: only
    rclone's empty config file of its own is, in a folder removed when the reading ends. JobFailed when rclone fails."""
    if destinations.rclone_path() is None:
        raise JobFailed("rclone is not installed on this machine (apt install rclone)")
    with tempfile.TemporaryDirectory(prefix="omniacli-rclone-") as tmp:
        try:
            env = await destinations.environment(dest, Path(tmp))
        except JobFailed as exc:
            raise JobFailed(hidden(str(exc), dest)[:600]) from None
        proc = await asyncio.create_subprocess_exec(
            destinations.RCLONE, "cat", "--contimeout=5s", "--low-level-retries=3",
            destinations.remote(dest, folder, name), env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
        ended = False
        try:
            while True:
                piece = await proc.stdout.read(PIECE)
                if not piece:
                    break
                yield piece
            said = (await proc.stderr.read()).decode(errors="replace")
            code = await proc.wait()
            ended = True
            if code:
                lines = [line for line in said.splitlines() if line.strip()]
                raise JobFailed(hidden(f"rclone cat on {dest.name}: " + " | ".join(lines[-3:]), dest)[:600])
        finally:
            if not ended and proc.returncode is None:
                await ops._terminate(proc)


def hidden(text: str, dest: destinations.Destination) -> str:
    """What rclone said with the destination's name in place of where it is: its host, bucket, folder and every
    setting's value (an S3 access key's id among them), never said in an answer or a log (the review of b0922e3)."""
    return destinations.hidden(text, dest)


async def _read_small(dest: destinations.Destination, folder: str, name: str, most: int) -> bytes | None:
    """A small file of the destination, in memory (None: it is not there)."""
    data = bytearray()
    pieces = cat(dest, folder, name)
    try:
        async for piece in pieces:
            data += piece
            if len(data) > most:
                raise Refused(f"The facts of {name} are too big to be facts")
    except JobFailed as exc:
        if "not found" in str(exc).lower() or "no such file" in str(exc).lower():
            return None
        raise
    finally:
        await pieces.aclose()
    return bytes(data)


def _with_key(dest: destinations.Destination, entry: dict) -> destinations.Destination:
    """dest (the destination of now: its settings reach the place) with the key of entry (now's or a superseded one)."""
    return destinations.Destination(dest.name, dest.kind, dest.path, dest.workspace, dict(dest.settings),
                                    str(entry.get("key") or ""))


async def facts_of(record: dict, name: str, server: str, role: str, file: str) -> tuple[destinations.Destination, dict]:
    """(the destination with the key that opens it, the facts) of the copy of file in name, checked: its facts open
    with the key of now or a superseded one of the same place (the newest first), they are the facts of this copy and
    of the machine of the snapshot. Refused otherwise."""
    dest = kept_destinations(record).get(name)
    if dest is None:
        raise Refused(f"No destination {name} is kept for this machine")
    folder, copy = f"{server}/{role}", file + destinations.SUFFIX
    found = known_folders(record).get(folder)
    if found is None or (found.get("uploaded") and dest.workspace):
        raise Refused(f"{folder} is not an instance of this machine")
    if not sqldump.RESTORE_NAME.fullmatch(file):
        raise Refused(f"{file[:80]} is not a backup")
    sealed = await _read_small(dest, folder, offsitefacts.facts_name(copy), MAX_FACTS)
    if sealed is None:
        raise Refused(f"{copy} has no facts in {name}: an upload interrupted, or not a copy of this machine")
    for entry in offsitecentral.keys_for(record, name):
        try:
            plain = pullcrypto.decrypt_bytes(pullcrypto.parse_key(str(entry.get("key") or "")), offsitefacts.CONTEXT,
                                             sealed, "the facts")
            facts = json.loads(plain)
        except (pullcrypto.PullerCryptoError, ValueError):
            continue
        if not isinstance(facts, dict) or not offsitefacts.bound(facts, folder, copy):
            raise Refused(f"The facts beside {copy} are not its facts")
        if not record.get("machine") or facts.get("machine") != record["machine"]:
            raise Refused(f"{copy} is a copy of another machine: its facts say so")
        if isinstance(facts.get("size"), bool) or not isinstance(facts.get("size"), int) or facts["size"] < 0 or \
                not isinstance(facts.get("sha256"), str) or len(facts["sha256"]) != 64:
            raise Refused(f"The facts of {copy} say no SHA-256 and size")
        return _with_key(dest, entry), facts
    raise Refused(f"The facts of {copy} open with no key kept for {name}: the copies were made with another key")


async def decrypted(dest: destinations.Destination, server: str, role: str, file: str,
                    facts: dict) -> AsyncIterator[bytes]:
    """The backup decrypted as its copy arrives; its last piece only once the SHA-256 and the size of the whole are
    the facts'. pullcrypto.PullerCryptoError or Refused at the piece where it fails: the caller ends the answer there."""
    copy = file + destinations.SUFFIX
    opener = pullcrypto.StreamDecryptor(pullcrypto.parse_key(dest.key), destinations.CONTEXT, copy)
    digest, size = hashlib.sha256(), 0
    pieces = cat(dest, f"{server}/{role}", copy)
    try:
        async for piece in pieces:
            plain = opener.feed(piece)
            if plain:
                digest.update(plain)
                size += len(plain)
                # the last chunk of a whole copy is never empty (pullcrypto.encrypt_file): the chunks before it are
                # less than the facts' size. As much or more is another copy, and its bytes never reach the size the
                # answer says before the SHA-256 is checked (the review of b0922e3: a bigger copy under this name gave
                # a download whole and wrong)
                if size >= facts["size"]:
                    raise Refused(f"{copy} is longer than its facts say")
                yield plain
    finally:
        # rclone ended at once when the answer ends before (the browser stopped, a chunk did not open)
        await pieces.aclose()
    last = opener.finish()
    digest.update(last)
    size += len(last)
    if size != facts["size"] or digest.hexdigest() != facts["sha256"]:
        raise Refused(f"{copy} decrypted is not the backup its facts say (SHA-256 or size)")
    if last:
        yield last
