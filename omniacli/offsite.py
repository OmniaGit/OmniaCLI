# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The off-site queue (AD-016 §16.2-16.3, slice 2): every backup of a production made by this machine is copied,
encrypted, to its instance's destination (destinations.effective) by a job of its own, never by the job that made it.

- The copy holds LOCK, one for the machine, never the instance's: an update with a backup before it starts and ends
  while the copy of that backup runs (constraint 2), and one copy at a time shares the outgoing line.
- What enters the queue: a file of a production's backup folder that this machine made (its receipt says "here",
  backupcheck.record: a zip brought from a link has none), born after its destination became the instance's
  ("since": from the next backup, D2), not copied there yet, not failed too often nor too recently.
- Who starts it: one place, not the 14 that make a backup. The end of every job on a production (a watcher of
  JobManager, as deploys.Recorder), a round every ROUND seconds and one at the start: a copy lost to a stop of
  OmniaCLI is taken again there.
- The job that made the backup ends as it did; its log says «Off-site copy: job <id>», or, with no destination, the
  warning «No off-site copy: …» (it ends with warnings, never refused: constraint 7).
- The receipt of each copy is in the backups' receipts (.omniacli-backups.json, beside the SHA-256): for each
  destination when it was tried, copied, the error and the tries. It is what the queue and the messages read; whether
  a copy is still there is the destination's listing's to say (slice 3).
- The facts (slice 3, offsitefacts): written after each copy, they make it present; the rotation reads them only of
  the copies it would delete, and deletes only the copies of this machine (its id in their facts) or born before it
  wrote facts (constraint 4). A copy of another machine is left, and the rotation counts again without it.
- The rotation there, by kind: the automatic backups (scheduled_) by the instance's rotation, the
  last KEEP_PRE_UPDATE of before an update, the automatic archives (scheduled_archive_) with the automatic backups
  (Carlo, 01/12/2026); the backups and the archives made by hand never (Carlo, 25/11/2026). It runs in the destination
  of now and in those of before that the receipts of the backups still here name (UX-016 rule 7).
- The listing of each destination (Listings): once for the destination, recursive, kept TTL seconds in memory and read
  again in the background; a request waits for it at most WAIT seconds (constraint 5). It is the truth on presence:
  the receipts say tries and errors.
- The uploaded databases (slice 7, UploadArea): each workspace's import area is copied by the same queue to the
  machine's default (upload_effective), in <uploads_server>/<workspace>; a copy there expires UPLOAD_KEEP_DAYS after it was made
  (expire_in, after each copy of an upload, and expire_uploads each hour), only this machine's.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import backupcheck, destinations, instancearchive, offsitefacts, offsiterestore, ops
from .schedules import SCHEDULED_PREFIX, rotation_kept
from .config import ConfigError
from .jobs import FAILED, Job, JobFailed, JobManager
from .uploads import NAME as UPLOAD_NAME

_logger = logging.getLogger(__name__)

# the lock of the copies: one for the machine (a job key, never an instance's server/role)
LOCK = "_offsite"
# the round that takes the copies not started at the end of a job (OmniaCLI stopped, a destination back)
ROUND = 600
# the first round after the start
FIRST_ROUND = 30
# the disk of the backups keeps the encrypted copy beside the backup for the time of the copy: its size and this
SPACE_MARGIN = 1 << 30
# a copy that failed is tried again by a round after so many seconds, at most TRIES times; then the next backup
RETRY_AFTER = 1800
TRIES = 3
# beside the receipts in a backup folder: each destination's streak of failed copies (failing)
STREAKS = ".omniacli-offsite.json"
# who starts the copies, in the jobs' list and the access log
SOURCE = "off-site queue"
# the restore try of the first Sunday (AD-016 §16.7): the folder 700 on the disk of the backups its copy is brought
# into, <backups>/.offsite-try-<job>, deleted at its end and, left by a stop of OmniaCLI, at the start (sweep)
TRY_PREFIX = ".offsite-try-"
# in a backup's receipt: the try from its copy asked by the run that made it, {destination, run, job, at}, until it ends
TRY_KEY = "try_from"
# the lock of the tries: one for the machine (one download at a time); the instance is held only for the restore
TRY_LOCK = "_offsite_try"
# how long an ask waits for its copy: then the try is on the file here (the review of 06f5dc1)
TRY_WAIT = 24 * 3600
# the kinds of backup, by the start of their name (schedules.SCHEDULED_PREFIX, ops.PRE_UPDATE_PREFIX)
AUTOMATIC, PRE_UPDATE, BY_HAND = "automatic", "pre-update", "by hand"

# --- the uploaded databases (AD-016 §16.8, slice 7) -------------------------------------------------------------------
# A workspace's import area (the Backups page's Upload a backup, MCP's upload_backup) goes off site as the backups do,
# by the same queue: to the machine's default destination only (never a workspace's: D4, UX-016 §9), in
# <uploads_server(machine)>/<workspace>/, with its facts (server that folder, role the workspace, kind UPLOADED). The
# folder is the machine's own (a tag of its id, never its id nor its name: the folder shows in a customer's Dropbox):
# two machines with a workspace of the same name sharing a destination never write over each other's upload of the
# same name, nor expire it (the review of 6036e0b). An upload is the file of whoever uploaded it, kept
# UPLOAD_KEEP_DAYS on the machine and as long off site, counted from when it was copied there (the listing's time),
# never from a date in its name: a backup made elsewhere in 2025 and uploaded today is today's. It is neither an
# automatic backup (no rotation by count) nor one by hand (those are never deleted off site, Carlo 25/11/2026): it
# expires, here and there, as the uploads always did here.
UPLOADS = "_uploads"
UPLOADS_SERVER = re.compile(r"_uploads-[0-9a-f]{16}")
UPLOADED = "uploaded"
UPLOAD_KEEP_DAYS = 30
# the import areas, in the folder of the backups (app.imports_folder)
IMPORTS = ".imports"
# the destinations this machine copied an upload to, beside its id (600, in the purge): the hourly expiry lists only
# those, and there only the machine's uploads folder
UPLOAD_PLACES = "offsite-uploads.json"


def uploads_server(machine: str) -> str:
    """The folder of a machine's uploads in a destination: _uploads-<16 hex of a SHA-256 of its id>."""
    return f"{UPLOADS}-{hashlib.sha256(f'omniacli uploads {machine}'.encode()).hexdigest()[:16]}"


def imports_folder(settings, workspace: str) -> Path:
    """Where the databases sent to a workspace wait (700, 600 each)."""
    return settings.backup_dir / IMPORTS / workspace


@dataclass(frozen=True)
class UploadArea:
    """A workspace's import area, as the queue reads an instance: its files are the backups to copy, its folder there
    <server>/<workspace> (destinations.instance_folder; server the machine's uploads_server), its jobs the
    workspace's."""

    workspace: str
    path: Path
    server: str

    @property
    def role(self) -> str:
        return self.workspace

    @property
    def key(self) -> str:
        return f"{self.server}/{self.workspace}"


def is_upload(instance) -> bool:
    return isinstance(instance, UploadArea)


def uploaded_files(folder: Path) -> list[str]:
    """The databases kept in an import area: never a .part, a facts file, a receipt or a restore's folder."""
    try:
        return sorted(p.name for p in folder.iterdir() if p.is_file() and UPLOAD_NAME.fullmatch(p.name))
    except OSError:
        return []


def upload_effective(settings, found: dict | None = None, choices=None) -> destinations.Effective:
    """Where the uploads go: the machine's default (never a workspace's), from when it became the default; none."""
    path = settings.destinations_file
    if found is None:
        try:
            found = destinations.load_destinations(path) if path is not None else {}
        except ConfigError:
            found = {}
    choices = choices if choices is not None else destinations.load_choices(path)
    default = found.get(choices.default) if choices.default else None
    if default is not None and not default.workspace:
        return destinations.Effective(default, destinations.FROM_DEFAULT, "", choices.default_since)
    return destinations.Effective(None, destinations.FROM_NONE)


def copied_at(modified: str) -> datetime.datetime | None:
    """When a copy was made there (the time its destination's listing says), in this machine's time."""
    try:
        when = datetime.datetime.fromisoformat(modified.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.astimezone().replace(tzinfo=None) if when.tzinfo else when


def kind_of(name: str) -> str:
    if name.startswith(SCHEDULED_PREFIX):
        return AUTOMATIC
    if name.startswith(ops.PRE_UPDATE_PREFIX):
        return PRE_UPDATE
    return BY_HAND


def _mtime(path: Path) -> str:
    try:
        return datetime.datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
    except OSError:
        return ""


def receipt(folder: Path, name: str, dest: str) -> dict:
    """What the receipts say of the copy of name in dest: {tried, copied, error, tries, job}, {} for none."""
    found = ((backupcheck.load(folder).get(name) or {}).get("offsite") or {}).get(dest)
    return dict(found) if isinstance(found, dict) else {}


def write_receipt(folder: Path, name: str, dest: str, **values) -> None:
    """values written into the receipt of name's copy in dest (synchronous: no other write in between)."""
    data = backupcheck.load(folder)
    entry = data.get(name)
    if not isinstance(entry, dict):
        return
    places = entry.setdefault("offsite", {})
    places[dest] = {**(places.get(dest) or {}), **values}
    backupcheck.save(folder, data)


def made_here(folder: Path) -> dict[str, dict]:
    """The backups of folder this machine made: {name: their entry}, the files still there."""
    return {n: e for n, e in backupcheck.load(folder).items()
            if isinstance(e, dict) and e.get("here") and (folder / n).is_file()}


def uploads_here(folder: Path) -> dict[str, dict]:
    """The databases of an import area, each with its receipt ({} before its first copy): every one was received by
    this machine (a page's upload, an MCP client's PUT, a link's send)."""
    receipts = backupcheck.load(folder)
    return {n: receipts[n] if isinstance(receipts.get(n), dict) else {} for n in uploaded_files(folder)}


def upload_kept(folder: Path, name: str, sha256: str = "") -> None:
    """A database just kept under name in an import area: a receipt left by a file of the same name of before (deleted
    while no receipt was written since) is not its own, so its copy is made; with its SHA-256 when it was read while
    it was received (the copy reads it then, else it computes it)."""
    data = backupcheck.load(folder)
    if name in data or sha256:
        data.pop(name, None)
        if sha256:
            data[name] = {"here": True, "sha256": sha256}
        backupcheck.save(folder, data)


def upload_receipt(folder: Path, name: str) -> None:
    """The receipt of an uploaded database made at its first copy («here»: this machine received it)."""
    data = backupcheck.load(folder)
    if not isinstance(data.get(name), dict):
        data[name] = {"here": True}
        backupcheck.save(folder, data)


def _streaks(folder: Path) -> dict:
    try:
        data = json.loads((folder / STREAKS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_streaks(folder: Path, data: dict) -> None:
    tmp = folder / (STREAKS + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, folder / STREAKS)


def failing(folder: Path, dest: str) -> dict | None:
    """The copies to dest that failed since the last one that came: {since (the first failure), error, job (the last
    one), told}; None when the last copy came or none failed. Kept beside the receipts and not in them: a backup the
    rotation deletes here takes its receipt with it, never the streak, so one streak is one thing to look at and one
    «If it fails, tell», whatever the nights (constraint 7)."""
    found = _streaks(folder).get(dest)
    return dict(found) if isinstance(found, dict) and found.get("since") else None


def failed(folder: Path, dest: str, error: str, job: str) -> dict:
    """A copy to dest failed: the streak begun or carried on; the streak ({since, error, job, told})."""
    data = _streaks(folder)
    streak = data.get(dest) if isinstance(data.get(dest), dict) else {"since": destinations.now(), "told": False}
    streak.update(error=error[:600], job=job)
    data[dest] = streak
    _save_streaks(folder, data)
    return dict(streak)


def told(folder: Path, dest: str) -> None:
    """«If it fails, tell» of the streak of dest told: not again until a copy comes."""
    data = _streaks(folder)
    if isinstance(data.get(dest), dict):
        data[dest]["told"] = True
        _save_streaks(folder, data)


def given_up(folder: Path, dest: str) -> list[str]:
    """The backups made here whose copy to dest failed TRIES times and was never made: nothing takes them again."""
    return sorted(n for n, e in made_here(folder).items()
                  if (m := (e.get("offsite") or {}).get(dest) or {}) and not m.get("copied")
                  and (m.get("stopped") or int(m.get("tries") or 0) >= TRIES))


def came(folder: Path, dest: str) -> None:
    """A copy to dest came: its streak of failures is over."""
    data = _streaks(folder)
    if data.pop(dest, None) is not None:
        _save_streaks(folder, data)


# --- the listing of each destination (AD-016 constraint 5) -------------------------------------------------------------

# how long a listing is kept in memory before it is read again (in the background)
TTL = 600
# what a request waits for a listing being read, at most: then the destination «does not answer» on the page
WAIT = 5.0
# a recursive listing of the whole destination, once: the folders of every instance in one command
LIST_FLAGS = ("--files-only", "--no-mimetype", "-R", "--contimeout=5s", "--low-level-retries=1")
# who a copy without facts is of: born before this machine wrote facts (the release before)
LEGACY = "legacy"
# who a copy is of when its facts do not open with this machine's key: never this machine
UNREADABLE = "unreadable"


@dataclass
class Listed:
    """What a destination held when it was read: {folder: {name: (size, modified)}}, or why it could not be read."""

    at: float
    when: str
    files: dict = field(default_factory=dict)
    error: str = ""


def _fingerprint(dest) -> str:
    """What changes when a destination's settings, folder or key change (in memory only)."""
    return hashlib.sha256(json.dumps(dest.to_dict(), sort_keys=True).encode()).hexdigest()


async def list_all(dest) -> dict:
    """Every file of the destination, by folder: {folder: {name: (size, modified)}}; {} when its folder is not there."""
    return await list_under(dest, "")


async def list_under(dest, under: str) -> dict:
    """Every file under one folder of the destination ("" the whole of it), by folder from the destination's root:
    {folder: {name: (size, modified)}}; {} when that folder is not there."""
    try:
        out = await destinations.rclone(dest, "lsjson", *LIST_FLAGS,
                                        destinations.remote(dest, under) if under else destinations.remote(dest))
    except JobFailed as exc:
        if "directory not found" in str(exc).lower() or (under and "not found" in str(exc).lower()):
            return {}
        raise
    try:
        rows = json.loads(out[out.index("["):]) if "[" in out else []
    except ValueError:
        raise JobFailed(f"rclone lsjson on {dest.name}: not a list") from None
    files: dict = {}
    for row in rows if isinstance(rows, list) else []:
        path = str(row.get("Path") or row.get("Name") or "")
        if under:
            path = f"{under}/{path}"
        folder, _, name = path.rpartition("/")
        if name:
            files.setdefault(folder, {})[name] = (int(row.get("Size") or 0), str(row.get("ModTime") or ""))
    return files


class Listings:
    """The listing of each destination, in memory: read once for the destination (every instance's folder in it),
    kept TTL seconds, read again in the background; a request waits for one at most WAIT seconds."""

    def __init__(self, learn: Callable | None = None):
        self._found: dict[str, tuple[str, Listed]] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._since: dict[str, float] = {}
        # after a read, in the same background task: whose the copies are (OffsiteQueue.learn)
        self.learn = learn

    def current(self, dest) -> Listed | None:
        found = self._found.get(dest.name)
        return found[1] if found is not None and found[0] == _fingerprint(dest) else None

    def reading_for(self, dest) -> float:
        """How long the listing of dest has been read (0: it is not read now)."""
        task = self._tasks.get(dest.name)
        return time.monotonic() - self._since.get(dest.name, time.monotonic()) if task and not task.done() else 0.0

    def refresh(self, dest, force: bool = False) -> asyncio.Task | None:
        """The listing of dest read again when it is older than TTL (or force): its task, None when it is fresh."""
        listed = self.current(dest)
        if not force and listed is not None and time.monotonic() - listed.at < TTL:
            return None
        task = self._tasks.get(dest.name)
        if task is not None and not task.done():
            return task
        task = asyncio.get_running_loop().create_task(self._read(dest))
        self._tasks[dest.name], self._since[dest.name] = task, time.monotonic()
        return task

    async def _read(self, dest) -> None:
        fingerprint = _fingerprint(dest)
        try:
            listed = Listed(time.monotonic(), destinations.now(), await list_all(dest))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a destination that cannot be read is said on its row, never raised
            listed = Listed(time.monotonic(), destinations.now(), {}, str(exc)[:600] or type(exc).__name__)
        self._found[dest.name] = (fingerprint, listed)
        if self.learn is not None and not listed.error:
            try:
                await self.learn(dest, listed)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - what is not learnt stays unknown, read again next time
                _logger.exception("off-site copies: whose the copies in %s are", dest.name)

    async def ready(self, dests, wait: float = 0.0) -> dict:
        """{name: its listing or None} of dests, those not fresh read again; waited for at most wait seconds."""
        tasks = [t for t in (self.refresh(d) for d in dests) if t is not None]
        if wait > 0 and tasks:
            await asyncio.wait(tasks, timeout=wait)
        return {d.name: self.current(d) for d in dests}

    def change(self, dest, folder: str, added: dict | None = None, removed=()) -> None:
        """What a copy, its facts or a deletion changed in a listing kept here: no reading again for it."""
        listed = self.current(dest)
        if listed is None or listed.error:
            return
        names = listed.files.setdefault(folder, {})
        for name in removed:
            names.pop(name, None)
        names.update(added or {})

    async def stop(self) -> None:
        tasks = [t for t in self._tasks.values() if not t.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def copies_in(names: dict, facts_since: str) -> dict:
    """The copies present in a folder's listing ({name: (size, modified)}): {backup file: {copy, size, time, facts}}:
    a copy with its facts, or one of the release before (LEGACY, born before this machine wrote facts); a copy without
    facts born after is an upload interrupted, not present (constraint 3)."""
    found = {}
    for name, (size, modified) in names.items():
        if not name.endswith(destinations.SUFFIX) or name.startswith("."):
            continue
        has = offsitefacts.facts_name(name) in names
        if has or offsitefacts.legacy(name, modified, facts_since):
            found[name[:-len(destinations.SUFFIX)]] = {"copy": name, "size": size, "facts": has,
                                                      "time": offsitefacts.born(name, modified)}
    return found


# whether the automatic full archives (scheduled_archive_) are rotated off site as the other automatic backups (True)
# or kept as the ones by hand, never deleted by the rotation (False). Carlo, 01/12/2026: the automatic archives rotate
# off site as the other automatic backups (in their pool, as they rotate on the machine); the backups and the archives
# made by hand are never deleted (his answer 2 of 25/11/2026)
ROTATE_AUTOMATIC_ARCHIVES = True


def rotation_kind(name: str) -> str:
    """The kind the rotation off site goes by: AUTOMATIC, PRE_UPDATE, else BY_HAND (never deleted); an automatic
    archive by ROTATE_AUTOMATIC_ARCHIVES."""
    kind = kind_of(name)
    if kind == AUTOMATIC and name.startswith(SCHEDULED_PREFIX + instancearchive.PREFIX) and not ROTATE_AUTOMATIC_ARCHIVES:
        return BY_HAND
    return kind


# whose the copies are, once their facts were read: beside the machine's id, mode 600 (in the purge)
OWNERS = "offsite-owners.json"


def load_owners(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {tuple(k.split("|")): str(v) for k, v in (data.items() if isinstance(data, dict) else ())
            if isinstance(k, str) and k.count("|") == 3}


def save_owners(path: Path, owners: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"|".join(k): v for k, v in sorted(owners.items())}, fh, indent=0)
    os.replace(tmp, path)


class NotThisMachine(JobFailed):
    """A copy off site that is another machine's (or this machine's id cannot be read): never deleted from here."""


@dataclass
class Pending:
    instance: object
    path: Path
    dest: destinations.Destination


class OffsiteQueue:
    """The queue: pending (what is to copy), start (the jobs), the watcher of the jobs' end, the round.

    rotation(instance) -> (daily, weekly, monthly) of its automatic backups; tell(instance, what, detail) -> the line
    of the job that says whom its automatic backups' «If it fails, tell» told, "" when it names nobody; copied(job_id, copy_id): the
    job that made a backup and the copy of it (the schedule's row takes the copy's outcome)."""

    def __init__(self, settings, jobs: JobManager, instance_of: Callable[[str], object | None],
                 rotation: Callable[[object], tuple[int, int, int]] | None = None,
                 tell=None, copied: Callable[[str, str], None] | None = None,
                 recopied: Callable[[str, str], None] | None = None,
                 tried: Callable[[str, str], None] | None = None):
        self.settings = settings
        # the run that made a backup and the restore try from its copy (the schedule's row takes its outcome)
        self.tried = tried or (lambda run_id, trial_id: None)
        # (folder, file) of the tries from a copy queued or running, and their job: never twice
        self._trying: dict[tuple[str, str], str] = {}
        # each try's job: (instance, backup path, the destination asked, whether from the copy); and the tries whose
        # action began (one that ends before has its failure written and told by its end, try_ended)
        self._tries: dict[str, tuple] = {}
        self._acted: set[str] = set()
        self._telling: set[asyncio.Task] = set()
        jobs.listeners.append(self.try_ended)
        self.jobs = jobs
        self.instance_of = instance_of
        self.rotation = rotation or (lambda instance: (7, 4, 12))
        self.tell = tell
        self.copied = copied or (lambda job_id, copy_id: None)
        # a file copied again in a new job (a copy interrupted by a restart): old job, new job (the row follows it)
        self.recopied = recopied or (lambda old, new: None)
        # (folder, file, destination) of the copies queued or running, and their job: never twice
        self._queued: dict[tuple[str, str, str], str] = {}
        self._task: asyncio.Task | None = None
        # this machine's id and since when it writes facts (offsitefacts.identity): made at the start, before any copy;
        # a file that cannot be read is never replaced: no copy, no rotation, no deletion off site until it is mended
        try:
            self.machine = offsitefacts.identity(settings.jobs_dir.parent)
            self.identity_error = ""
        except offsitefacts.IdentityError as exc:
            _logger.error("off-site copies: %s", exc)
            self.machine, self.identity_error = {"id": "", "facts_since": "", "also": []}, str(exc)
        # whose each copy is, once its facts were read ((destination, path, folder, copy) -> machine id, LEGACY or
        # UNREADABLE): facts never change; kept on the disk, read once for the lists (in the background), the
        # rotation, a fetch and a deletion
        self.owners_file = settings.jobs_dir.parent / OWNERS
        self.owners: dict[tuple[str, str, str, str], str] = load_owners(self.owners_file)
        self.listings = Listings(self.learn)
        # the destinations an upload was copied to (expire_uploads lists only those), and how many copies each one's
        # uploads folder kept at the last expiry
        self.upload_places_file = settings.jobs_dir.parent / UPLOAD_PLACES
        self.upload_places: set[str] = self._load_upload_places()
        self.uploads_left: dict[str, int] = {}
        # an upload's copy deleted off site (workspace, destination, copy): the app writes it in the access log
        self.upload_deleted: Callable[[str, str, str], None] = lambda ws, dest, copy: None

    # --- what is to copy -------------------------------------------------------------------------------------------

    def productions(self) -> list:
        return [srv.production for srv in self.settings.servers.values()
                if srv.active and srv.production is not None and srv.production.plugin.has_backup]

    def folder(self, instance) -> Path:
        if is_upload(instance):
            return instance.path
        return self.settings.backup_dir / instance.server / instance.role

    def upload_areas(self, names=None) -> list[UploadArea]:
        """The import areas of the workspaces (names: of those only)."""
        return [UploadArea(ws, imports_folder(self.settings, ws), self.uploads_server())
                for ws in sorted(self.settings.workspaces) if names is None or ws in names]

    def upload_area(self, ws: str) -> UploadArea:
        return UploadArea(ws, imports_folder(self.settings, ws), self.uploads_server())

    def facts_since(self, instance) -> str:
        """Since when a copy of instance needs its facts to be present: an upload's always (none was copied before
        this slice: a copy without facts is an upload interrupted, never one of the release before)."""
        return "" if is_upload(instance) else self.machine["facts_since"]

    def said(self, instance, dest) -> str:
        """How a job of instance names dest (destinations.said_to): an upload's area is a workspace's, so the
        machine's destination is «a destination of the server» to whoever reads its job."""
        if is_upload(instance):
            return destinations.OF_THE_SERVER if not dest.workspace else ""
        return destinations.said_to(self.settings, instance, dest)

    def pending(self, instance, found=None, choices=None, staging=None, now: datetime.datetime | None = None,
                ) -> tuple[destinations.Effective, list[Pending]]:
        """The effective destination of instance and its backups still to copy there, the oldest first (an import
        area: the machine's default and its uploaded databases)."""
        if is_upload(instance):
            eff = upload_effective(self.settings, found, choices)
            entries = uploads_here(instance.path) if eff.destination is not None else {}
        else:
            eff = destinations.effective(self.settings, instance, found, choices, staging)
            if eff.destination is None or self.jobs.frozen(instance.key):
                return eff, []
            entries = made_here(self.folder(instance))
        if eff.destination is None:
            return eff, []
        folder = self.folder(instance)
        now = now or datetime.datetime.now()
        out = []
        for name, entry in entries.items():
            path = folder / name
            born = _mtime(path)
            if eff.since and born < eff.since:
                continue
            if (str(folder), name, eff.destination.name) in self._queued:
                continue
            mark = ((entry.get("offsite") or {}).get(eff.destination.name)) or {}
            if mark.get("copied") or mark.get("stopped"):
                continue
            if mark.get("error"):
                last = str(mark.get("tried") or "")
                if int(mark.get("tries") or 0) >= TRIES:
                    continue
                if last and (now - datetime.datetime.fromisoformat(last)).total_seconds() < RETRY_AFTER:
                    continue
            out.append((born, Pending(instance, path, eff.destination)))
        return eff, [p for _, p in sorted(out, key=lambda item: item[0])]

    def start(self, item: Pending) -> Job:
        """The job of a copy, under LOCK: shown with its instance (an upload's: with its workspace), holding none."""
        said = self.said(item.instance, item.dest)
        key = (str(item.path.parent), item.path.name, item.dest.name)
        before = receipt(item.path.parent, item.path.name, item.dest.name).get("job")

        async def action(job: Job) -> None:
            try:
                await self.copy(job, item.instance, item.path, item.dest.name)
            finally:
                self._queued.pop(key, None)
        upload = is_upload(item.instance)
        job = self.jobs.submit(f"Off-site copy of {item.path.name} to {said or item.dest.name}",
                               [] if upload else [item.instance.key], SOURCE, action,
                               workspace=item.instance.workspace if upload else "", locks=[LOCK])
        self._queued[key] = job.id
        job.result["offsite_copy"] = item.path.name
        if before and before != job.id:
            self.recopied(str(before), job.id)
        return job

    def scan(self, instances=None) -> list[Job]:
        """The copies of instances (the productions and the import areas when None) started: their jobs."""
        try:
            found = destinations.load_destinations(self.settings.destinations_file) \
                if self.settings.destinations_file is not None else {}
        except ConfigError as exc:
            _logger.warning("off-site queue: %s", exc)
            return []
        choices = destinations.load_choices(self.settings.destinations_file)
        staging = destinations.staging_servers(self.settings)
        started = []
        for instance in [*self.productions(), *self.upload_areas()] if instances is None else instances:
            started += [self.start(p) for p in self.pending(instance, found, choices, staging)[1]]
            started += self.tries_due(instance)
        return started

    # --- the watcher of the jobs' end ------------------------------------------------------------------------------

    async def begin(self, job: Job) -> None:
        return None

    async def end(self, job: Job) -> None:
        """A job on a production ended: the backups it made go to the queue (its log says which job copies them),
        or, with no destination, its warning; then the copies of that production still to do."""
        if is_try(job):
            # a try from a copy makes no backup: the backup of its run, made in the same second, is not its own
            return
        since = job.started or job.created
        staging = destinations.staging_servers(self.settings)
        for key in job.instances:
            instance = self.instance_of(key)
            if instance is None or instance.role != "production" or not instance.plugin.has_backup:
                continue
            folder = self.folder(instance)
            made = {n for n in made_here(folder) if _mtime(folder / n) >= since[:19]}
            eff, todo = self.pending(instance, staging=staging)
            if made and eff.why == destinations.FROM_NONE:
                # (the name it chose is not said: one of the machine's would reach a workspace's people)
                text = (f"No off-site copy: {key} has no destination" + (" it may use" if eff.chosen else "")
                        + " and the server has no default one")
                job.warn(text)
                job.result["offsite_none"] = text
            started = {item.path.name: self.start(item).id for item in todo}
            if eff.destination is None:
                continue
            for name in sorted(made):
                # its copy: started now, or by the round while this job still ran (queued, running, or already ended:
                # the receipt names it)
                copy_id = started.get(name) or self._queued.get((str(folder), name, eff.destination.name)) \
                    or receipt(folder, name, eff.destination.name).get("job")
                if not copy_id:
                    continue
                job.log(f"Off-site copy: job {copy_id}")
                job.result.setdefault("offsite_jobs", []).append(copy_id)
                self.copied(job.id, copy_id)

    # --- the copy -------------------------------------------------------------------------------------------------

    async def copy(self, job: Job, instance, path: Path, name: str) -> None:
        folder = path.parent
        try:
            dest = destinations.load_destinations(self.settings.destinations_file).get(name)
        except ConfigError as exc:
            raise JobFailed(str(exc)) from None
        upload = is_upload(instance)
        if dest is None:
            # (a workspace's people read the streak and the job: not the name of one of the machine's)
            gone = ("The default destination of the server is no longer there" if upload else
                    f"No destination {name} for {instance.key}" if not self.settings.workspace_of(instance.server)
                    else f"The destination of {instance.key} is no longer there")
            await self._failed(path, name, gone, job, instance)
            raise JobFailed(gone)
        said = self.said(instance, dest)
        if not path.is_file():
            # rotated away here before its turn (the last 3 before an update, the automatic rotation), an upload
            # deleted or expired: no failure
            job.log(f"{path.name} is no longer in the backups of {instance.key}: nothing to copy" if not upload else
                    f"{path.name} is no longer in the import area of workspace {instance.workspace}: nothing to copy")
            return
        if upload:
            upload_receipt(folder, path.name)
        write_receipt(folder, path.name, name, tried=destinations.now(), job=job.id)
        try:
            size = path.stat().st_size
            free = shutil.disk_usage(folder).free
            if free < size + SPACE_MARGIN:
                raise JobFailed(f"Not enough space on the disk of the backups to encrypt {path.name}: "
                                f"{_gb(size + SPACE_MARGIN)} needed, {_gb(free)} free")
            if self.identity_error:
                raise JobFailed(f"This machine's id cannot be read: {self.identity_error}")
            remote_folder = destinations.instance_folder(instance)
            # an upload's copy: rclone without the job (its people read it), its error said as «of the server»
            name_there = await destinations.upload(job, dest, path, remote_folder, said, quiet=upload)
            # the facts after the copy: without them the copy is not there (constraint 3)
            sha = str((backupcheck.load(folder).get(path.name) or {}).get("sha256") or "")
            if not sha:
                # an upload from the page has none written (a 50 GB request does not wait for it): made here
                sha = await destinations.at_lowest(backupcheck._sha256, path)
                data = backupcheck.load(folder)
                if isinstance(data.get(path.name), dict):
                    data[path.name]["sha256"] = sha
                    backupcheck.save(folder, data)
            facts = await destinations.at_lowest(offsitefacts.of_backup, self.machine["id"], instance,
                                                 instance.workspace if upload else
                                                 self.settings.workspace_of(instance.server) or "", path, sha,
                                                 UPLOADED if upload else kind_of(path.name))
            if upload:
                # 30 days from when it was uploaded (its file's time here), never the date in its name
                facts["time"] = _mtime(path)
            await offsitefacts.put(job, dest, remote_folder, name_there, facts, said)
        except asyncio.CancelledError:
            by = self.jobs.stopping(job.id) if self.jobs is not None else None
            if by:
                # stopped by a person: not taken again by the round (a try, and the mark); not the destination's fault
                mark = receipt(folder, path.name, name)
                write_receipt(folder, path.name, name, error=f"stopped by {by}", stopped=True,
                              tries=int(mark.get("tries") or 0) + 1)
            raise
        except Exception as exc:  # noqa: BLE001 - every failure is in the receipt and the streak, then the job's
            await self._failed(path, name, str(exc), job, instance)
            raise
        write_receipt(folder, path.name, name, copied=destinations.now(), error="", tries=0)
        came(folder, name)
        modified = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.listings.change(dest, remote_folder, {name_there: (path.stat().st_size, modified),
                                                   offsitefacts.facts_name(name_there): (0, modified)})
        self.owners[(dest.name, dest.path, remote_folder, name_there)] = self.machine["id"]
        self.keep_owners()
        job.log(f"Copied off site: {path.name}")
        if upload:
            self.upload_copied_to(dest.name)
            try:
                # this workspace's uploads only: its job never names another workspace's files (the review of 6036e0b)
                await self.expire_in(job, dest, said, workspaces=[instance.workspace])
            except JobFailed as exc:
                # what rclone or the facts said, without where the destination is
                job.warn(f"The uploads off site older than {UPLOAD_KEEP_DAYS} days were not looked for in "
                         f"{said or dest.name}: {destinations.hidden(str(exc), dest, said)}")
            return
        trial = self.try_after(instance, path, name)
        if trial is not None:
            job.result["offsite_try"] = trial.id
            job.log(f"Restore try from this copy: job {trial.id}")
        await self.rotate(job, instance, dest, said)

    async def _failed(self, path: Path, name: str, error: str, job: Job, instance=None) -> None:
        """A copy that failed: its receipt (a try more), the streak, and «If it fails, tell» of the automatic backups
        when an automatic copy fails and the streak has not told yet: once a streak, never every night (constraint 7),
        whatever kind of backup opened it."""
        folder = path.parent
        mark = receipt(folder, path.name, name)
        write_receipt(folder, path.name, name, error=error[:600], tries=int(mark.get("tries") or 0) + 1)
        streak = failed(folder, name, error, job.id)
        if instance is not None and not is_upload(instance):
            # the try of the first Sunday waits for no copy that failed: on the file here, with a warning
            trial = self.try_after(instance, path, name)
            if trial is not None:
                job.result["offsite_try"] = trial.id
                job.log(f"Restore try of the file here: job {trial.id}")
        if instance is None or is_upload(instance) or streak.get("told") or kind_of(path.name) != AUTOMATIC \
                or self.tell is None:
            return
        line = await self.tell(instance, f"off-site copy failed on {instance.key}", f"{error}\n\nJob {job.id}: {job.title}")
        if line:
            told(folder, name)
            job.log(line)

    async def rotate(self, job: Job, instance, dest, said: str) -> None:
        """The rotation off site after a copy, by kind (rotation_kind), in the destination of now and in those of
        before that the receipts of the backups still here name, when they still exist and the instance may use them.
        A failure is a warning: the copy came."""
        try:
            found = destinations.load_destinations(self.settings.destinations_file)
        except ConfigError:
            found = {dest.name: dest}
        named = {d for e in backupcheck.load(self.folder(instance)).values() if isinstance(e, dict)
                 for d, m in (e.get("offsite") or {}).items() if isinstance(m, dict) and m.get("copied")}
        places = [dest] + [found[n] for n in sorted(named - {dest.name})
                           if n in found and destinations.usable(found[n], instance, self.settings)]
        for place in places:
            told = said if place is dest else destinations.said_to(self.settings, instance, place)
            try:
                await self.rotate_in(job, instance, place, told)
            except JobFailed as exc:
                job.warn(f"The rotation off site did not run in {told or place.name}: {exc}")

    def mine(self, owner: str | None) -> bool:
        """Whether a copy of that owner is this machine's: its id, an id of before it took (also), or a copy of before
        the facts; never anything while its id cannot be read."""
        if self.identity_error or owner is None:
            return False
        return owner == LEGACY or owner == self.machine["id"] or owner in self.machine.get("also", [])

    def known_owner(self, dest, folder: str, copy: str) -> str | None:
        return self.owners.get((dest.name, dest.path, folder, copy))

    def keep_owners(self) -> None:
        try:
            save_owners(self.owners_file, self.owners)
        except OSError as exc:
            _logger.warning("off-site copies: %s not written: %s", self.owners_file, exc)

    async def owner(self, dest, folder: str, copy: str, has_facts: bool) -> str:
        """Whose copy is: the machine id of its facts (read once, kept), LEGACY for one born before facts, UNREADABLE
        for facts that do not open with this key or are not its facts, "" for none."""
        if not has_facts:
            return LEGACY
        key = (dest.name, dest.path, folder, copy)
        if key not in self.owners:
            try:
                facts = await offsitefacts.read(dest, folder, copy)
            except offsitefacts.Unreadable:
                # another machine's with another key for the same folder, or facts that are not this copy's
                facts = {"machine": UNREADABLE}
            if facts is None:
                return ""
            self.owners[key] = str(facts.get("machine") or "")
            self.keep_owners()
        return self.owners[key]

    def receipts_say(self, instance, dest, folder: str, present: dict) -> None:
        """The copies the receipts here say this machine made (of the backups still here): its own, facts unread."""
        if self.identity_error:
            return
        for backup, entry in made_here(self.folder(instance)).items():
            if backup in present and ((entry.get("offsite") or {}).get(dest.name) or {}).get("copied"):
                self.owners.setdefault((dest.name, dest.path, folder, present[backup]["copy"]), self.machine["id"])

    async def learn(self, dest, listed: Listed) -> None:
        """After a listing of dest, in its background task: whose the copies of this machine's instances' folders are
        (the receipts, else their facts, read once and kept); the owners of copies gone forgotten. A copy whose owner
        is not known yet is never a row of this machine (places_of)."""
        changed = False
        areas = [] if dest.workspace else self.upload_areas()
        for inst in [i for srv in self.settings.servers.values() for i in srv.instances.values()] + areas:
            if not is_upload(inst) and (not inst.plugin.has_backup or not destinations.usable(dest, inst, self.settings)):
                continue
            folder = destinations.instance_folder(inst)
            names = listed.files.get(folder, {})
            present = copies_in(names, self.facts_since(inst))
            self.receipts_say(inst, dest, folder, present)
            for key in [k for k in self.owners if k[:3] == (dest.name, dest.path, folder) and k[3] not in names]:
                self.owners.pop(key)
                changed = True
            for backup, copy in present.items():
                if copy["facts"] and self.known_owner(dest, folder, copy["copy"]) is None:
                    try:
                        await self.owner(dest, folder, copy["copy"], True)
                    except JobFailed:
                        continue
        if changed:
            self.keep_owners()

    async def remove(self, job: Job | None, dest, folder: str, copy: str, has_facts: bool, why: str,
                     said: str = "") -> None:
        """A copy and its facts deleted there."""
        if job is not None:
            job.log(f"--- delete {copy} on {said or dest.name}: {why}")
        try:
            await destinations.rclone(dest, "deletefile", destinations.remote(dest, folder, copy))
            if has_facts:
                await destinations.rclone(dest, "deletefile",
                                          destinations.remote(dest, folder, offsitefacts.facts_name(copy)))
        except JobFailed as exc:
            raise JobFailed(destinations.hidden(str(exc), dest, said) if said else str(exc)) from None
        self.listings.change(dest, folder, removed=(copy, offsitefacts.facts_name(copy)))
        self.owners.pop((dest.name, dest.path, folder, copy), None)
        self.keep_owners()

    async def rotate_in(self, job: Job, instance, dest, said: str = "") -> None:
        """The rotation in one destination. Each kind's kept copies are counted among the copies there not known to
        be another machine's. The facts are read only of the copies it would delete, and of those it would keep in
        their place when the receipts here do not say they are this machine's (once: then known). Only when none of
        them is another machine's are they deleted; else those are left out and the kept counted again without
        them (constraint 4). A copy of this machine left without facts by an upload given up goes too."""
        if self.identity_error:
            raise JobFailed(f"This machine's id cannot be read: {self.identity_error}")
        folder = destinations.instance_folder(instance)
        files = (await list_all(dest)).get(folder, {})
        present = copies_in(files, self.machine["facts_since"])
        here = self.folder(instance)
        for backup, entry in made_here(here).items():
            mark = (entry.get("offsite") or {}).get(dest.name) or {}
            copy = backup + destinations.SUFFIX
            if copy in files and backup not in present and not mark.get("copied") \
                    and (str(here), backup, dest.name) not in self._queued \
                    and (mark.get("stopped") or int(mark.get("tries") or 0) >= TRIES):
                await self.remove(job, dest, folder, copy, False, "an upload interrupted, without its facts", said)
        # this machine's for sure: the copies its receipts say it made of the backups still here (their facts unread)
        self.receipts_say(instance, dest, folder, present)
        daily, weekly, monthly = self.rotation(instance)
        policies = {AUTOMATIC: lambda times: rotation_kept(times, daily, weekly, monthly),
                    PRE_UPDATE: lambda times: set(sorted(times, key=times.get, reverse=True)[:ops.KEEP_PRE_UPDATE])}
        for kind, kept in policies.items():
            # a copy whose owner is not known yet counts as this machine's until its facts say otherwise
            pool = {b: datetime.datetime.fromisoformat(p["time"]) for b, p in present.items()
                    if p["time"] and rotation_kind(b) == kind
                    and (self.known_owner(dest, folder, p["copy"]) is None
                         or self.mine(self.known_owner(dest, folder, p["copy"])))}
            while True:
                keep = kept(pool)
                out = sorted(set(pool) - keep, key=pool.get)
                # whose are the ones it would delete, and the ones it would keep in their place when not known (a
                # copy of another machine kept would let one of this machine go): read once, then known
                unsure = [b for b in keep if self.known_owner(dest, folder, present[b]["copy"]) is None]
                others = [b for b in [*out, *unsure]
                          if not self.mine(await self.owner(dest, folder, present[b]["copy"], present[b]["facts"]))]
                if not others:
                    for backup in out:
                        await self.remove(job, dest, folder, present[backup]["copy"], present[backup]["facts"],
                                          "out of the rotation", said)
                    break
                # another machine's (a server of the same name, the same folder): left, and the kept counted again
                # without them, before anything is deleted
                for backup in others:
                    pool.pop(backup)
                    job.log(f"--- {present[backup]['copy']} on {said or dest.name}: a copy of another machine, left")

    # --- the restore try of the first Sunday, from the copy (AD-016 §16.7, slice 8) --------------------------------

    def sunday(self, job: Job, instance, made: Path) -> str:
        """The run of the first Sunday of the month made made: when it is to be copied (its instance's effective
        destination, made here, born after its since, not copied yet), the try from that copy is asked in its receipt,
        to run after the copy; how the run names the destination. "" when no copy is to be made: the run tries the file
        here, as the other weeks."""
        eff, todo = self.pending(instance)
        if eff.destination is None:
            return ""
        folder = made.parent
        if made.name not in {p.path.name for p in todo} and \
                (str(folder), made.name, eff.destination.name) not in self._queued:
            return ""
        data = backupcheck.load(folder)
        entry = data.get(made.name)
        if not isinstance(entry, dict):
            return ""
        entry[TRY_KEY] = {"destination": eff.destination.name, "run": job.id, "job": "",
                          "at": datetime.datetime.now().isoformat(timespec="seconds")}
        backupcheck.save(folder, data)
        return destinations.said_to(self.settings, instance, eff.destination) or eff.destination.name

    def _asked(self, folder: Path, name: str) -> dict | None:
        entry = backupcheck.load(folder).get(name)
        asked = entry.get(TRY_KEY) if isinstance(entry, dict) else None
        return dict(asked) if isinstance(asked, dict) and asked.get("destination") else None

    def _set_try(self, folder: Path, name: str, job_id: str | None) -> None:
        """The job of the try asked for name written in its receipt; None: the try ended, the ask taken away."""
        data = backupcheck.load(folder)
        entry = data.get(name)
        if not isinstance(entry, dict) or not isinstance(entry.get(TRY_KEY), dict):
            return
        if job_id is None:
            entry.pop(TRY_KEY)
        else:
            entry[TRY_KEY]["job"] = job_id
        backupcheck.save(folder, data)

    def _destination(self, name: str):
        try:
            return destinations.load_destinations(self.settings.destinations_file).get(name)
        except ConfigError:
            return None

    def _said(self, instance, name: str) -> str:
        """How the try's job names the destination name: said_to, or its name; a destination gone is «of the server»
        to a workspace's instance (it may have been the machine's)."""
        dest = self._destination(name)
        if dest is not None:
            return destinations.said_to(self.settings, instance, dest) or name
        return destinations.OF_THE_SERVER if self.settings.workspace_of(instance.server) else name

    def try_after(self, instance, path: Path, dest_name: str) -> Job | None:
        """The copy of path to dest_name came, or failed: the try its run asked started, from the copy when it came,
        else on the file here; None when none was asked of that copy or it is under way."""
        folder = path.parent
        asked = self._asked(folder, path.name)
        if asked is None or asked["destination"] != dest_name or (str(folder), path.name) in self._trying:
            return None
        mark = receipt(folder, path.name, dest_name)
        copied = bool(mark.get("copied")) and not mark.get("error")
        why = "" if copied else \
            f"The copy to {self._said(instance, dest_name)} did not come: the try is on the file here (its job says why)"
        return self.start_try(instance, path, asked, why)

    def tries_due(self, instance, now: datetime.datetime | None = None) -> list[Job]:
        """The tries asked and not ended (OmniaCLI stopped before they ended), started: from the copy when it came,
        on the file here when it failed, when the asked destination is no longer the instance's and nothing copies
        there, or after TRY_WAIT without the copy (the review of 06f5dc1: an ask never stays)."""
        folder = self.folder(instance)
        now = now or datetime.datetime.now()
        effective = None
        started = []
        for name, entry in made_here(folder).items():
            asked = entry.get(TRY_KEY)
            if not isinstance(asked, dict) or not asked.get("destination") or (str(folder), name) in self._trying \
                    or (str(folder), name, asked["destination"]) in self._queued:
                continue
            dest_name = asked["destination"]
            mark = (entry.get("offsite") or {}).get(dest_name) or {}
            said = self._said(instance, dest_name)
            if mark.get("copied") or mark.get("error"):
                copied = bool(mark.get("copied")) and not mark.get("error")
                why = "" if copied else f"The copy to {said} did not come: the try is on the file here (its job says why)"
            else:
                if effective is None:
                    effective = destinations.effective(self.settings, instance)
                try:
                    waited = (now - datetime.datetime.fromisoformat(str(asked.get("at") or ""))).total_seconds()
                except ValueError:
                    waited = 0
                if effective.destination is None or effective.destination.name != dest_name:
                    why = f"{said} is no longer the destination of {instance.key}: the try is on the file here"
                elif waited > TRY_WAIT:
                    why = (f"The copy to {said} did not come within {TRY_WAIT // 3600} hours: the try is on the file "
                           "here")
                else:
                    continue
            started.append(self.start_try(instance, folder / name, dict(asked), why))
        return started

    def start_try(self, instance, path: Path, asked: dict, why: str) -> Job:
        """The job of the try: from the copy when why is "", else on the file here with why as its warning. It holds
        TRY_LOCK (one download at a time on the machine), and its instance only for the restore (verify_backup uses it,
        as the try of the other weeks): schedules, updates and deploys never wait for a download (the review of
        06f5dc1). The ask ends with the job, whatever its end, but a stop of OmniaCLI (try_ended)."""
        folder, name = path.parent, asked["destination"]
        said = self._said(instance, name)

        async def action(job: Job) -> None:
            self._acted.add(job.id)
            await self.try_copy(job, instance, path, name, said, why)
        title = f"Restore try of {path.name}" + ("" if why else f" from its copy in {said}")
        job = self.jobs.submit(title, [instance.key], SOURCE, action, locks=[TRY_LOCK])
        self._trying[(str(folder), path.name)] = job.id
        self._tries[job.id] = (instance, path, asked, not why)
        job.result["offsite_try_of"] = path.name
        if not why:
            job.result["offsite_try_from"] = True
        self._set_try(folder, path.name, job.id)
        if asked.get("run"):
            self.tried(str(asked["run"]), job.id)
        return job

    def try_ended(self, job: Job) -> None:
        """A listener of the jobs' end: a try ended, whatever its end (stopped or refused before its action began
        too): its ask taken away; one that failed before its action began has its failure written and told, as one
        that failed in it (the review of 06f5dc1)."""
        found = self._tries.pop(job.id, None)
        if found is None:
            return
        instance, path, asked, from_copy = found
        key = (str(path.parent), path.name)
        if self._trying.get(key) == job.id:
            self._trying.pop(key)
        acted = job.id in self._acted
        self._acted.discard(job.id)
        self._set_try(path.parent, path.name, None)
        if job.status == FAILED and not acted:
            task = asyncio.get_running_loop().create_task(
                self._try_failed(job, instance, path, asked["destination"] if from_copy else "", job.error or "failed"))
            self._telling.add(task)
            task.add_done_callback(self._telling.discard)

    async def _try_failed(self, job: Job, instance, path: Path, origin: str, error: str) -> None:
        """A try that failed: written in the receipt of the backup here, and the automatic backups' «If it fails,
        tell» told (the run's own one, as when the run tried the file itself)."""
        result = {"time": datetime.datetime.now().isoformat(timespec="seconds"), "ok": False, "detail": error[:500]}
        if origin:
            result["from"] = origin
        backupcheck.tried(path, result)
        if self.tell is not None:
            what = "restore try from the off-site copy failed" if origin else "restore try failed"
            line = await self.tell(instance, f"{what} on {instance.key}", f"{error}\n\nJob {job.id}: {job.title}")
            if line:
                job.log(line)

    @contextlib.asynccontextmanager
    async def _holding(self, job: Job, instance):
        """The instance held for the restore of a try, as any job on it would hold it; refused when it is frozen."""
        lock = self.jobs.lock(instance.key)
        if lock.locked():
            job.log("Waiting for another job on the same instance to finish")
        async with lock:
            frozen = self.jobs.frozen(instance.key)
            if frozen:
                raise JobFailed(frozen)
            yield

    async def try_copy(self, job: Job, instance, path: Path, name: str, said: str, why: str) -> None:
        """The try: from the copy in name (brought into a folder 700 on the disk of the backups, decrypted, its SHA-256
        against the receipt of the file here, then verify_backup, the folder deleted); on the file here when why says
        why not, or when the disk has not the room. Any failure, of any kind, is written in the receipt and told
        (_try_failed), with nothing of where the destination is."""
        origin = ""
        try:
            if not why:
                job.log(f"--- Try from the copy in {said}")
                origin = name
                if await self._from_copy(job, instance, path, name, said):
                    return
                origin = ""
            else:
                job.warn(why)
            job.log(f"--- Try of the file here: {path.name}")
            if not path.is_file():
                raise JobFailed(f"{path.name} is no longer in the backups of {instance.key}: nothing to try")
            async with self._holding(job, instance):
                await backupcheck.verify(job, instance, path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every failure is written and told, then the job's
            failure = exc if isinstance(exc, JobFailed) else JobFailed(self._hidden(name, said, f"{type(exc).__name__}: {exc}"))
            await self._try_failed(job, instance, path, origin, str(failure))
            raise failure from None

    def _hidden(self, name: str, said: str, text: str) -> str:
        dest = self._destination(name)
        return destinations.hidden(text, dest, said) if dest is not None else text

    async def _from_copy(self, job: Job, instance, path: Path, name: str, said: str) -> bool:
        """The try from the copy; False when the disk of the backups has not the room for it (a warning: the caller
        tries the file here). Nothing of where the destination is in the job: its name, or said for a workspace's
        instance (destinations.hidden)."""
        dest = self._destination(name)
        if dest is None:
            job.warn(f"{said} is no longer a destination of this machine: the try is on the file here")
            return False
        if self.identity_error:
            raise JobFailed(f"This machine's id cannot be read: {self.identity_error}")

        def hidden(text: str) -> str:
            return destinations.hidden(text, dest, said)
        remote_folder = destinations.instance_folder(instance)
        copy = path.name + destinations.SUFFIX
        try:
            facts = await offsitefacts.read(dest, remote_folder, copy)
        except Exception as exc:  # noqa: BLE001 - said without where the destination is, as a failure
            raise JobFailed(hidden(str(exc) if isinstance(exc, JobFailed) else f"{type(exc).__name__}: {exc}")) \
                from None
        if facts is None:
            raise JobFailed(f"{copy} is not in {said} with its facts: no whole copy to try")
        if not self.mine(str(facts.get("machine") or "")):
            raise JobFailed(f"{copy} in {said} is a copy of another machine: not tried")
        # the room: the copy and the backup decrypted, then the backup and what the try unpacks (the facts say it of
        # the copies made since slice 6; of an older one, its size)
        size = facts.get("size") if isinstance(facts.get("size"), int) and not isinstance(facts.get("size"), bool) \
            else (path.stat().st_size if path.is_file() else 0)
        unpacked = facts.get("unpacked")
        unpacked = unpacked if isinstance(unpacked, int) and not isinstance(unpacked, bool) and unpacked > 0 else size
        need = max(2 * size, size + unpacked) + SPACE_MARGIN
        free = shutil.disk_usage(self.settings.backup_dir).free
        if free < need:
            job.warn(f"Not enough space on the disk of the backups to try the copy: {_gb(need)} needed, {_gb(free)} "
                     "free: the try is on the file here")
            return False
        here = self.settings.backup_dir / f"{TRY_PREFIX}{job.id}"
        here.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(here, 0o700)
        try:
            job.log(f"--- Bring the backup from {said}")
            try:
                got = await offsiterestore.bring(dest, remote_folder, copy, here)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - said without where the destination is, as a failure
                raise JobFailed(hidden(str(exc) if isinstance(exc, JobFailed) else f"{type(exc).__name__}: {exc}")) \
                    from None
            job.log(f"{got.name}: {got.stat().st_size} bytes, decrypted")
            async with self._holding(job, instance):
                await backupcheck.verify(job, instance, got, kept=path, origin=name,
                                         expected=str(facts.get("sha256") or ""))
        finally:
            await asyncio.to_thread(shutil.rmtree, here, True)
        return True

    def sweep(self) -> None:
        """The folders of the tries left by a stop of OmniaCLI deleted (at the start: none of them runs)."""
        running = set(self._trying.values())
        try:
            found = list(self.settings.backup_dir.iterdir())
        except OSError:
            return
        for path in found:
            if path.name.startswith(TRY_PREFIX) and path.is_dir() and path.name[len(TRY_PREFIX):] not in running:
                shutil.rmtree(path, ignore_errors=True)

    # --- the uploads (slice 7) ---------------------------------------------------------------------------------------

    def uploads_server(self) -> str:
        return uploads_server(self.machine["id"])

    def _load_upload_places(self) -> set[str]:
        try:
            data = json.loads(self.upload_places_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        return {str(n) for n in data} if isinstance(data, list) else set()

    def _keep_upload_places(self) -> None:
        tmp = self.upload_places_file.with_name(self.upload_places_file.name + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(sorted(self.upload_places), fh)
            os.replace(tmp, self.upload_places_file)
        except OSError as exc:
            _logger.warning("off-site copies: %s not written: %s", self.upload_places_file, exc)

    def upload_copied_to(self, name: str) -> None:
        """An upload was copied to the destination name: the hourly expiry lists it from now on."""
        if name not in self.upload_places:
            self.upload_places.add(name)
            self._keep_upload_places()

    def copies_busy(self) -> bool:
        """Whether a job holding or waiting for LOCK is not over (a copy, a Delete of an upload): the hourly expiry
        waits for the next hour, never deleting beside them (the review of 6036e0b)."""
        return any(not j.finished_flag and LOCK in (j.notes.get("locks") or []) for j in list(self.jobs.jobs.values()))

    async def _still_old(self, dest, folder: str, copy: str, limit: datetime.datetime) -> bool:
        """Whether the copy is still there and still older than limit, read again just before deleting it (out of a
        job, nothing holds LOCK: a copy made again under the same name in the meantime is new)."""
        try:
            out = await destinations.rclone(dest, "lsjson", "--no-mimetype", destinations.remote(dest, folder, copy))
            rows = json.loads(out[out.index("["):]) if "[" in out else []
        except (JobFailed, ValueError):
            return False
        when = copied_at(str((rows[0] if rows else {}).get("ModTime") or "")) if isinstance(rows, list) else None
        return when is not None and when < limit

    async def expire_in(self, job: Job | None, dest, said: str = "", now: datetime.datetime | None = None,
                        workspaces=None) -> list[tuple[str, str, str]]:
        """The uploads in dest (this machine's uploads folder, <uploads_server>/<workspace> of workspaces: all of this
        machine's when None) copied there more than UPLOAD_KEEP_DAYS ago deleted with their facts: the ones with facts
        of this machine (read once), and those without facts (an upload interrupted: the folder is this machine's
        own); by the time the destination's listing says, never by a date in the name. Out of a job each one is read
        again just before (_still_old). Each deletion told (upload_deleted: the access log, with its workspace). Only
        this machine's folder is listed. What was deleted, (destination, folder, copy)."""
        if self.identity_error:
            raise JobFailed(f"This machine's id cannot be read: {self.identity_error}")
        if dest.workspace:
            return []
        limit = (now or datetime.datetime.now()) - datetime.timedelta(days=UPLOAD_KEEP_DAYS)
        server = self.uploads_server()
        listed = await list_under(dest, server)
        gone, left = [], 0
        for ws in sorted(self.settings.workspaces if workspaces is None else workspaces):
            folder = f"{server}/{ws}"
            names = listed.get(folder) or {}
            with_facts = {c["copy"] for c in copies_in(names, "").values()}
            copies = sorted(n for n in names if n.endswith(destinations.SUFFIX) and not n.startswith("."))
            for copy in copies:
                when = copied_at(names[copy][1])
                has_facts = copy in with_facts
                if when is None or when >= limit or (has_facts and not self.mine(
                        await self.owner(dest, folder, copy, True))):
                    left += 1
                    continue
                if job is None and not await self._still_old(dest, folder, copy, limit):
                    left += 1
                    continue
                await self.remove(job, dest, folder, copy, has_facts,
                                  f"uploaded more than {UPLOAD_KEEP_DAYS} days ago" if has_facts else
                                  f"an upload interrupted, without its facts, more than {UPLOAD_KEEP_DAYS} days ago",
                                  said)
                gone.append((dest.name, folder, copy))
                self.upload_deleted(ws, dest.name, copy)
        if workspaces is None:
            self.uploads_left[dest.name] = left + sum(len(v) for k, v in listed.items()
                                                      if k.rpartition("/")[2] not in self.settings.workspaces)
        return gone

    async def expire_uploads(self) -> list[tuple[str, str, str]]:
        """expire_in, out of a copy (the hourly sweep of the import areas), in the destinations of the machine this
        machine ever copied an upload to (upload_copied_to): the uploads expire off site even when nothing is uploaded
        any more. Not while a job holds or waits for LOCK (copies_busy): the next hour. A destination whose uploads
        folder is empty is not listed again until an upload goes there; one that cannot be read is left for the next
        hour (logged, hidden)."""
        if self.copies_busy():
            return []
        try:
            found = destinations.load_destinations(self.settings.destinations_file) \
                if self.settings.destinations_file is not None else {}
        except ConfigError as exc:
            _logger.warning("the uploads off site: %s", exc)
            return []
        gone = []
        for name in sorted(self.upload_places):
            dest = found.get(name)
            if dest is None or dest.workspace:
                continue
            try:
                gone += await self.expire_in(None, dest)
            except JobFailed as exc:
                _logger.warning("the uploads off site in %s not expired: %s", dest.name,
                                destinations.hidden(str(exc), dest))
                continue
            if not self.uploads_left.get(name):
                self.upload_places.discard(name)
                self._keep_upload_places()
        return gone

    # --- where each backup is (places, UX-016 §7) ---------------------------------------------------------------

    def used(self, found: dict, choices=None, staging=None) -> dict:
        """The destinations the lists read: each instance's effective one, and those the receipts of its backups
        still here name (a destination of before keeps its copies, UX-016 rule 7); with a database uploaded, the
        machine's default too (where the uploads go) and those their receipts name."""
        names = set()
        for srv in self.settings.servers.values():
            for inst in srv.instances.values():
                if not inst.plugin.has_backup:
                    continue
                eff = destinations.effective(self.settings, inst, found, choices, staging)
                if eff.destination is not None:
                    names.add(eff.name)
                for entry in backupcheck.load(self.folder(inst)).values():
                    if isinstance(entry, dict):
                        names |= {d for d, m in (entry.get("offsite") or {}).items()
                                  if isinstance(m, dict) and m.get("copied")}
        for area in self.upload_areas():
            entries = uploads_here(area.path)
            if not entries:
                continue
            eff = upload_effective(self.settings, found, choices)
            if eff.destination is not None:
                names.add(eff.name)
            for entry in entries.values():
                names |= {d for d, m in (entry.get("offsite") or {}).items() if isinstance(m, dict) and m.get("copied")}
        return {n: found[n] for n in sorted(names) if n in found}

    def read_state(self, dest, listed: Listed | None) -> dict:
        """How the listing of dest is: ready (when it was read), reading (not yet, for less than WAIT), slow (it does
        not answer: read for longer than WAIT) or error (with why)."""
        if listed is not None and listed.error:
            return {"state": "error", "error": listed.error, "when": listed.when}
        if listed is not None:
            return {"state": "ready", "when": listed.when}
        return {"state": "slow" if self.listings.reading_for(dest) >= WAIT else "reading"}

    def places_of(self, instance, dests: dict, listed: dict) -> dict:
        """{backup: [{destination, state, copied, job}]} of instance, for the destinations dests ({name: dest}) it may
        use: present (its copy with its facts in the listing, known to be this machine's: its receipts or its facts,
        or one of before the facts), copying (its job queued or running), unknown (the listing not read, or not
        readable, and the receipt says it was copied; or a copy there whose owner is not known yet). A backup only
        off site (present, no file here) is the caller's row; a copy of an owner not known yet is never one."""
        folder = self.folder(instance)
        receipts = backupcheck.load(folder)
        remote_folder = destinations.instance_folder(instance)
        out: dict[str, list] = {}
        for name, dest in dests.items():
            if not destinations.usable(dest, instance, self.settings):
                continue
            got = listed.get(name)
            readable = got is not None and not got.error
            copies = copies_in(got.files.get(remote_folder, {}), self.facts_since(instance)) if readable else {}
            self.receipts_say(instance, dest, remote_folder, copies)
            for backup, copy in copies.items():
                owner = self.known_owner(dest, remote_folder, copy["copy"]) if copy["facts"] else LEGACY
                mark = ((receipts.get(backup) or {}).get("offsite") or {}).get(name) or {}
                if owner is None:
                    # whose it is is read in the background: «being read», never a row of this machine
                    out.setdefault(backup, []).append({"destination": name, "state": "unknown",
                                                       "copied": str(mark.get("copied") or ""), "owner": "unknown"})
                    continue
                if not self.mine(owner):
                    continue
                place = {"destination": name, "state": "present", "copied": str(mark.get("copied") or ""),
                         "size": copy["size"], "time": copy["time"], "copy": copy["copy"]}
                # a restore tried from this copy (the first Sunday, AD-016 §16.7): its pill says when
                verified = (receipts.get(backup) or {}).get("verified")
                if isinstance(verified, dict) and verified.get("ok") and verified.get("from") == name:
                    place["tried"] = str(verified.get("time") or "")
                out.setdefault(backup, []).append(place)
            for backup, entry in receipts.items():
                mark = ((entry or {}).get("offsite") or {}).get(name) if isinstance(entry, dict) else None
                job = self._queued.get((str(folder), backup, name))
                if job and backup not in copies:
                    out.setdefault(backup, []).append({"destination": name, "state": "copying", "job": job})
                elif not readable and isinstance(mark, dict) and mark.get("copied"):
                    out.setdefault(backup, []).append({"destination": name, "state": "unknown",
                                                       "copied": str(mark["copied"])})
        return out

    async def fetch(self, job: Job, instance, dest, copy: str, said: str = "") -> Path:
        """A copy brought back among the backups here («Bring back here»): its facts read first (one of another
        machine is not brought), then the copy, decrypted; its SHA-256 checked against the facts; its time and its
        receipt as when it was made (the queue does not copy it again where it is)."""
        folder = destinations.instance_folder(instance)
        here = self.folder(instance)
        try:
            facts = await offsitefacts.read(dest, folder, copy)
        except JobFailed as exc:
            raise JobFailed(destinations.hidden(str(exc), dest, said) if said else str(exc)) from None
        if facts is not None:
            self.owners[(dest.name, dest.path, folder, copy)] = str(facts.get("machine") or "")
            self.keep_owners()
            if not self.mine(str(facts.get("machine") or "")):
                raise JobFailed(f"{copy} is a copy of another machine with a server of the same name in the same "
                                "folder: it is not brought here")
        elif self.identity_error or not offsitefacts.legacy(copy, "", self.machine["facts_since"]):
            raise JobFailed(f"{copy} has no facts: an upload interrupted, not a whole copy")
        target = await destinations.fetch(job, dest, folder, copy, here, said)
        sha = await asyncio.to_thread(backupcheck._sha256, target)
        if facts is not None and facts.get("sha256") and facts["sha256"] != sha:
            target.unlink(missing_ok=True)
            raise JobFailed(f"{target.name}: its SHA-256 is not the one written when it was copied (a damaged copy)")
        job.log("its SHA-256 is the one written when it was copied" if facts and facts.get("sha256") else
                "no SHA-256 written with it (a copy of before the facts): written now")
        when = str((facts or {}).get("time") or offsitefacts.born(copy, ""))
        if when:
            stamp = datetime.datetime.fromisoformat(when).timestamp()
            os.utime(target, (stamp, stamp))
        data = backupcheck.load(here)
        data[target.name] = {"sha256": sha, "here": True,
                             "offsite": {dest.name: {"copied": str((facts or {}).get("copied") or destinations.now()),
                                                     "error": "", "tries": 0, "fetched": destinations.now()}}}
        backupcheck.save(here, data)
        return target

    async def delete_copies(self, job: Job, instance, backup: str, dests: dict,
                            deleted: Callable[[str], None]) -> list[str]:
        """The copies of backup in dests ({name: dest}) deleted, in a job: first whose each one is (its facts), and
        nothing deleted when one is another machine's (JobFailed, naming where); then each copy, deleted(name) at once
        (the access log), then its facts (a failure there is a warning: facts without a copy are no copy). The names
        of the destinations it was deleted from. An upload's (its job a workspace's people read): each destination named
        as said to them, and what rclone says hidden (destinations.hidden)."""
        if not is_upload(instance):
            return await self._delete_copies(job, instance, backup, dests, deleted, lambda dest: dest.name)
        try:
            return await self._delete_copies(job, instance, backup, dests, deleted,
                                             lambda dest: self.said(instance, dest) or dest.name)
        except JobFailed as exc:
            text = str(exc)
            for dest in dests.values():
                text = destinations.hidden(text, dest, self.said(instance, dest))
            raise type(exc)(text) from None

    async def _delete_copies(self, job: Job, instance, backup: str, dests: dict, deleted: Callable[[str], None],
                             shown: Callable) -> list[str]:
        folder = destinations.instance_folder(instance)
        found = []
        for name, dest in dests.items():
            # an upload's: only this machine's uploads folder is listed
            listed = await (list_under(dest, instance.server) if is_upload(instance) else list_all(dest))
            copy = copies_in(listed.get(folder, {}), self.facts_since(instance)).get(backup)
            if copy is not None:
                found.append((name, dest, copy))
        others = [shown(dest) for name, dest, copy in found
                  if not self.mine(await self.owner(dest, folder, copy["copy"], copy["facts"]))]
        if others:
            raise NotThisMachine(f"The copy of {backup} in {', '.join(others)} is not of this machine (another "
                                 "machine's, or this machine's id cannot be read): nothing deleted off site")
        gone = []
        for name, dest, copy in found:
            job.log(f"--- delete {copy['copy']} on {shown(dest)}")
            await destinations.rclone(dest, "deletefile", destinations.remote(dest, folder, copy["copy"]))
            gone.append(name)
            deleted(name)
            self.listings.change(dest, folder, removed=(copy["copy"],))
            self.owners.pop((dest.name, dest.path, folder, copy["copy"]), None)
            self.keep_owners()
            if copy["facts"]:
                facts = offsitefacts.facts_name(copy["copy"])
                try:
                    await destinations.rclone(dest, "deletefile", destinations.remote(dest, folder, facts))
                    self.listings.change(dest, folder, removed=(facts,))
                except JobFailed as exc:
                    said = shown(dest)
                    why = destinations.hidden(str(exc), dest, said) if said != dest.name else str(exc)
                    job.warn(f"The copy in {said} is deleted, its facts not ({why}): facts without a copy are no copy")
        if not found:
            job.log(f"No copy of {backup} off site")
        return gone

    # --- the round ------------------------------------------------------------------------------------------------

    def start_rounds(self) -> None:
        self.sweep()
        self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        await self.listings.stop()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        await asyncio.sleep(FIRST_ROUND)
        while True:
            try:
                self.scan()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the round must not stop
                _logger.exception("off-site queue: the round")
            await asyncio.sleep(ROUND)


def _gb(size: int) -> str:
    return f"{size / (1 << 30):.1f} GB"


def is_copy(job: Job) -> bool:
    return isinstance(job.result, dict) and bool(job.result.get("offsite_copy"))


def is_try(job: Job) -> bool:
    """The restore try of the first Sunday (OffsiteQueue.start_try)."""
    return isinstance(job.result, dict) and bool(job.result.get("offsite_try_of"))


def warned_for_none_only(job: Job) -> bool:
    """A job whose only warning is the missing destination: the production's one thing to look at says it."""
    text = job.result.get("offsite_none") if isinstance(job.result, dict) else None
    return bool(text) and job.warnings == [text]

