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
- The rotation there is the machine's, by kind (D3 and Carlo's answer of 25/11/2026): the automatic backups by the
  instance's rotation, the last KEEP_PRE_UPDATE of before an update; by hand and archives never deleted off site.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import backupcheck, destinations, ops
from .schedules import SCHEDULED_PREFIX, rotation_kept
from .config import ConfigError
from .jobs import Job, JobFailed, JobManager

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
# the kinds of backup, by the start of their name (schedules.SCHEDULED_PREFIX, ops.PRE_UPDATE_PREFIX)
AUTOMATIC, PRE_UPDATE, BY_HAND = "automatic", "pre-update", "by hand"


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


def failed(folder: Path, dest: str, error: str, job: str) -> bool:
    """A copy to dest failed: the streak begun or carried on. True when the streak is new (to tell)."""
    data = _streaks(folder)
    new = not isinstance(data.get(dest), dict)
    streak = data.get(dest) if not new else {"since": destinations.now()}
    streak.update(error=error[:600], job=job)
    data[dest] = streak
    _save_streaks(folder, data)
    return new


def came(folder: Path, dest: str) -> None:
    """A copy to dest came: its streak of failures is over."""
    data = _streaks(folder)
    if data.pop(dest, None) is not None:
        _save_streaks(folder, data)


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
                 tell=None, copied: Callable[[str, str], None] | None = None):
        self.settings = settings
        self.jobs = jobs
        self.instance_of = instance_of
        self.rotation = rotation or (lambda instance: (7, 4, 12))
        self.tell = tell
        self.copied = copied or (lambda job_id, copy_id: None)
        # (folder, file, destination) of the copies queued or running: never twice
        self._queued: set[tuple[str, str, str]] = set()
        self._task: asyncio.Task | None = None

    # --- what is to copy -------------------------------------------------------------------------------------------

    def productions(self) -> list:
        return [srv.production for srv in self.settings.servers.values()
                if srv.active and srv.production is not None and srv.production.plugin.has_backup]

    def folder(self, instance) -> Path:
        return self.settings.backup_dir / instance.server / instance.role

    def pending(self, instance, found=None, choices=None, staging=None, now: datetime.datetime | None = None,
                ) -> tuple[destinations.Effective, list[Pending]]:
        """The effective destination of instance and its backups still to copy there, the oldest first."""
        eff = destinations.effective(self.settings, instance, found, choices, staging)
        if eff.destination is None or self.jobs.frozen(instance.key):
            return eff, []
        folder = self.folder(instance)
        now = now or datetime.datetime.now()
        out = []
        for name, entry in made_here(folder).items():
            path = folder / name
            born = _mtime(path)
            if eff.since and born < eff.since:
                continue
            if (str(folder), name, eff.destination.name) in self._queued:
                continue
            mark = ((entry.get("offsite") or {}).get(eff.destination.name)) or {}
            if mark.get("copied"):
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
        """The job of a copy, under LOCK: shown with its instance, holding none."""
        said = destinations.said_to(self.settings, item.instance, item.dest)
        key = (str(item.path.parent), item.path.name, item.dest.name)
        self._queued.add(key)

        async def action(job: Job) -> None:
            try:
                await self.copy(job, item.instance, item.path, item.dest.name)
            finally:
                self._queued.discard(key)
        job = self.jobs.submit(f"Off-site copy of {item.path.name} to {said or item.dest.name}",
                               [item.instance.key], SOURCE, action, locks=[LOCK])
        job.result["offsite_copy"] = item.path.name
        return job

    def scan(self, instances=None) -> list[Job]:
        """The copies of instances (the productions when None) started: their jobs."""
        try:
            found = destinations.load_destinations(self.settings.destinations_file) \
                if self.settings.destinations_file is not None else {}
        except ConfigError as exc:
            _logger.warning("off-site queue: %s", exc)
            return []
        choices = destinations.load_choices(self.settings.destinations_file)
        staging = destinations.staging_servers(self.settings)
        started = []
        for instance in self.productions() if instances is None else instances:
            started += [self.start(p) for p in self.pending(instance, found, choices, staging)[1]]
        return started

    # --- the watcher of the jobs' end ------------------------------------------------------------------------------

    async def begin(self, job: Job) -> None:
        return None

    async def end(self, job: Job) -> None:
        """A job on a production ended: the backups it made go to the queue (its log says which job copies them),
        or, with no destination, its warning; then the copies of that production still to do."""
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
            for item in todo:
                copy = self.start(item)
                if item.path.name in made:
                    job.log(f"Off-site copy: job {copy.id}")
                    job.result.setdefault("offsite_jobs", []).append(copy.id)
                    self.copied(job.id, copy.id)

    # --- the copy -------------------------------------------------------------------------------------------------

    async def copy(self, job: Job, instance, path: Path, name: str) -> None:
        folder = path.parent
        try:
            dest = destinations.load_destinations(self.settings.destinations_file).get(name)
        except ConfigError as exc:
            raise JobFailed(str(exc)) from None
        if dest is None:
            raise JobFailed(f"No destination {name} for {instance.key}")
        said = destinations.said_to(self.settings, instance, dest)
        now = destinations.now()
        write_receipt(folder, path.name, name, tried=now, job=job.id)
        try:
            if not path.is_file():
                raise JobFailed(f"{path.name} is no longer in the backups of {instance.key}")
            size = path.stat().st_size
            free = shutil.disk_usage(folder).free
            if free < size + SPACE_MARGIN:
                raise JobFailed(f"Not enough space on the disk of the backups to encrypt {path.name}: "
                                f"{_gb(size + SPACE_MARGIN)} needed, {_gb(free)} free")
            await destinations.upload(job, dest, path, destinations.instance_folder(instance), said)
        except Exception as exc:  # noqa: BLE001 - every failure is in the receipt and the streak, then the job's
            mark = receipt(folder, path.name, name)
            write_receipt(folder, path.name, name, error=str(exc)[:600], tries=int(mark.get("tries") or 0) + 1)
            new = failed(folder, name, str(exc), job.id)
            if new and kind_of(path.name) == AUTOMATIC and self.tell is not None:
                # once for a streak of failures, never every night (constraint 7): the first after a copy that came
                said = await self.tell(instance, f"off-site copy failed on {instance.key}",
                                       f"{exc}\n\nJob {job.id}: {job.title}")
                if said:
                    job.log(said)
            raise
        write_receipt(folder, path.name, name, copied=destinations.now(), error="", tries=0)
        came(folder, name)
        job.log(f"Copied off site: {path.name}")
        await self.rotate(job, instance, dest, said)

    async def rotate(self, job: Job, instance, dest, said: str) -> None:
        """The machine's rotation there, by kind; also in the destinations of before still named by the receipts (the
        copies made there go by the same rotation, UX-016 rule 7). A failure is a warning: the copy came."""
        where = destinations.instance_folder(instance)
        daily, weekly, monthly = self.rotation(instance)

        def newest(count: int):
            return lambda times: set(sorted(times, key=lambda n: times[n], reverse=True)[:count])
        try:
            found = destinations.load_destinations(self.settings.destinations_file)
        except ConfigError:
            found = {}
        others = {n for e in made_here(self.folder(instance)).values() for n in (e.get("offsite") or {})} - {dest.name}
        for there in [dest, *(found[n] for n in sorted(others) if n in found)]:
            if not destinations.usable(there, instance, self.settings):
                continue
            told = destinations.said_to(self.settings, instance, there) if there is not dest else said
            try:
                await destinations.rotate(job, there, where, SCHEDULED_PREFIX,
                                          lambda times: rotation_kept(times, daily, weekly, monthly), said=told)
                await destinations.rotate(job, there, where, ops.PRE_UPDATE_PREFIX, newest(ops.KEEP_PRE_UPDATE),
                                          said=told)
            except JobFailed as exc:
                job.warn(f"The rotation off site did not run: {exc}")

    # --- the round ------------------------------------------------------------------------------------------------

    def start_rounds(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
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


def warned_for_none_only(job: Job) -> bool:
    """A job whose only warning is the missing destination: the production's one thing to look at says it."""
    text = job.result.get("offsite_none") if isinstance(job.result, dict) else None
    return bool(text) and job.warnings == [text]

