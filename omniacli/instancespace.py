# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The space of a measured instance (AD-019 19.4, slice 4): one point a day,
read at AT_HOUR (after the night's backups) in the queue of the log's reads
(instancelog.InstanceLog), by one fixed query, read only and 10 s at most,
the way the mail goes (composehelper.SPACE_QUERY: the root helper's pg-space
for a compose project, its own database service, the machine's cluster or a
database on another machine; psql as Odoo connects for a venv):
- the database: pg_database_size;
- the attachments: the sum of file_size of each distinct store_fname (a file
  shared by attachments counts once), never du on the filestore.

The points are kept KEEP_DAYS in space.jsonl of the instance's folder of the
history (600, a line a day, the last line of a day wins), apart from the
14 days of the 5-minute points: they go with the folder (a rename, a
deletion, a move), and the history's cap counts them.

The forecast: the growth a day is the median of the slopes between every two
points of the last WINDOW_DAYS (Theil-Sen: a day of a big import or of a
cleaning does not bend it), none with fewer than MIN_POINTS points. The disk
is the one that holds the instance: its workspace's disk (its database too,
dedicated or in the machine's cluster: the cluster's tablespace of a workspace
is on its disk), else the machine's disk of its filestore; what the disks'
history (diskhistory.py) recorded of it last. The day it is full: its free
room over the growth of what of the instance is on it, or the disk's own
forecast when that comes first. The cause «Spazio» (UX-018 §3): the disk over
the Options' disk warning, or full within FULL_WITHIN days.

Only numbers are kept and told: no name of a file, a path or a database."""

from __future__ import annotations

import datetime
import json
import logging
import os
import statistics
import time
from pathlib import Path

from . import disks, ops, pgreport
from .diskhistory import forecast as disk_forecast
from .composehelper import SPACE_QUERY
from .jobs import JobFailed

_logger = logging.getLogger(__name__)

FILE = "space.jsonl"
STATE = "space.json"
KEEP_DAYS = 400
AT_HOUR = 5  # the daily point, after the night's backups
RETRY = 3600  # a read that failed is tried again after an hour, not every round
WINDOW_DAYS = 30
MIN_POINTS = 3
FULL_WITHIN = 14
MIN_APART = 12 * 3600  # two points closer than this give no slope of their own
TIMEOUT = 20  # the whole command; the query stops at 10 s, the connection at 5 s
CONNECT = "connect_timeout=5"
DAY = 86400
# why there is no point: a sentence, never a zero
NO_ODOO = "no_odoo"  # the database has no ir_attachment
UNREADABLE = "unreadable"
NOT_YET = "not_yet"


class NoOdoo(Exception):
    """The database has no ir_attachment."""


def answer(out: str) -> dict:
    if 'relation "ir_attachment" does not exist' in out:
        raise NoOdoo()
    for line in out.splitlines():
        if line.startswith("{"):
            found = json.loads(line)
            if isinstance(found, dict):
                return found
    raise JobFailed(f"the database did not answer: {' | '.join(out.splitlines()[-2:])[:300]}")


async def ask(instance) -> dict:
    """{database, attachments, files} in bytes of the instance's database (SPACE_QUERY)."""
    cmd, env = pgreport._command(instance, "pg-space")
    if env is None:
        code, out = await ops.capture(cmd, timeout=TIMEOUT)
    else:
        code, out = await ops.capture([*cmd, "-X", "-At", "-q", "-v", "ON_ERROR_STOP=1", "-d", CONNECT,
                                       "-c", SPACE_QUERY], env=env, timeout=TIMEOUT)
    if code:
        answer(out)
        raise JobFailed(f"the space of the database cannot be read: {out[-300:]}")
    return answer(out)


def local_day(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(t))


class InstanceSpace:
    """Reads the space of an instance once a day and keeps its points."""

    def __init__(self, history):
        self.history = history

    def _path(self, key: str, name: str) -> Path:
        return self.history.folder(key) / name

    def points(self, key: str, since: float = 0) -> list[dict]:
        """The daily points {t, d, db, at, n} after since, oldest first; for a day the last line wins."""
        try:
            text = self._path(key, FILE).read_text(encoding="utf-8")
        except OSError:
            return []
        found: dict[str, dict] = {}
        for line in text.splitlines():
            try:
                point = json.loads(line)
            except ValueError:
                continue
            if isinstance(point, dict) and isinstance(point.get("t"), int) and isinstance(point.get("d"), str) \
                    and point["t"] >= since:
                found[point["d"]] = point
        found = sorted(found.values(), key=lambda p: p["t"])
        # past KEEP_DAYS before the newest point a day goes (the file drops it at its next rewrite)
        return [p for p in found if p["t"] > found[-1]["t"] - KEEP_DAYS * DAY] if found else found

    def state(self, key: str) -> dict:
        """The last read: {at, state (None: read; NO_ODOO, UNREADABLE, NOT_YET)}."""
        try:
            found = json.loads(self._path(key, STATE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            found = {}
        if not isinstance(found, dict) or not found:
            return {"at": None, "state": NOT_YET}
        return {"at": found.get("at"), "state": found.get("state")}

    def _write(self, path: Path, text: str, append: bool = False) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if append:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as out:
                out.write(text)
            return
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        os.replace(tmp, path)

    def due(self, key: str, now: float) -> bool:
        """Whether today's point is to read: none yet today and past AT_HOUR (the very first at once, so the section
        has a number from the first day); a read that failed waits RETRY."""
        state = self.state(key)
        if state["state"] is not None and state["state"] != NOT_YET and state["at"] and now - state["at"] < RETRY:
            return False
        found = self.points(key, now - 2 * DAY)
        if found and found[-1]["d"] == local_day(now):
            return False
        if not found and not self._path(key, FILE).exists():
            return True
        return time.localtime(now).tm_hour >= AT_HOUR

    async def read(self, instance, now: float | None = None) -> dict | None:
        """Today's point of the instance, read and kept; None when it cannot be read (the state says why)."""
        key = instance.key
        now = now if now is not None else time.time()
        try:
            found = await ask(instance)
        except NoOdoo:
            self._write(self._path(key, STATE), json.dumps({"at": int(now), "state": NO_ODOO}))
            return None
        except (JobFailed, OSError, ValueError) as exc:
            _logger.info("monitor: the space of %s is not read: %s", key, str(exc)[:200])
            self._write(self._path(key, STATE), json.dumps({"at": int(now), "state": UNREADABLE}))
            return None
        point = {"t": int(now), "d": local_day(now), "db": int(found.get("database") or 0),
                 "at": int(found.get("attachments") or 0), "n": int(found.get("files") or 0)}
        path = self._path(key, FILE)
        kept = [p for p in self.points(key) if p["t"] >= now - KEEP_DAYS * DAY and p["d"] != point["d"]]
        try:
            lines = path.read_text(encoding="utf-8").count("\n")
        except OSError:
            lines = 0
        if lines > len(kept) + 1 + 30:
            # the days past KEEP_DAYS and the days read again go, now and then: the file stays a line a day
            self._write(path, "".join(json.dumps(p, separators=(",", ":")) + "\n" for p in [*kept, point]))
        else:
            self._write(path, json.dumps(point, separators=(",", ":")) + "\n", append=True)
        self._write(self._path(key, STATE), json.dumps({"at": int(now), "state": None}))
        return point


# --- the disk that holds an instance ---------------------------------------------------------------------------------

STALE_DAYS = 2  # a disk's record older than this is not told as its state: the disks' history stopped recording


def instance_disk(instance, workspace: str | None, history, where: str, customer: bool = False,
                  now: float | None = None) -> tuple[dict | None, bool]:
    """The disk that holds the instance, as the disks' history (diskhistory.DiskHistory) recorded it last: {kind,
    used, free, total, percent, day, full}, mount for the machine's people of a machine's disk; {kind, day, stale}
    when that record is older than STALE_DAYS (its numbers and its forecast are not told: they would stay as they
    were for ever); None when it is not recorded. And whether its database is on it:
    - an instance of a workspace: the workspace's disk, its database too when in its own database service or in the
      machine's cluster (whose tablespace of a workspace is on its disk);
    - else the machine's disk of what it writes (its plugin's disk_paths: Odoo's filestore), or of its compose
      project's folder, which holds its volumes (stacktemplates: ./<folder> only): its own database service is
      there; a database in the cluster or of a venv is somewhere not known, not counted.
    where: instancemonitor.where_kind of the instance."""
    now = now if now is not None else time.time()
    mount = None
    if workspace:
        entry = history.workspaces.get(workspace)
    else:
        paths = [p for _, p in (instance.plugin.disk_paths(instance) if instance.plugin is not None else [])]
        if not paths and instance.restart.type == "compose" and getattr(instance.restart, "service", None):
            paths = [str(instance.restart.service)]
        mount = disks.holder(paths[0], list(history.disks)) if paths else None
        entry = history.disks.get(mount) if mount else None
    if not entry or not entry.get("points"):
        return None, False
    day, used, free, total = entry["points"][-1][:4]
    kind = "workspace" if workspace else "machine"
    here = where in ("service", "cluster") if workspace else (where == "service" and instance.restart.type == "compose")
    age = (datetime.date.fromtimestamp(now) - datetime.date.fromisoformat(day)).days
    if age > STALE_DAYS:
        return {"kind": kind, "day": day, "stale": True}, here
    disk = {"kind": kind, "used": used, "free": free, "total": total,
            "percent": round(used * 100.0 / (used + free), 1) if used + free else None, "day": day,
            "full": disk_forecast(entry["points"])["full"], "stale": False}
    if mount and not customer:
        disk["mount"] = mount
    return disk, here


# --- the forecast and what the page, REST and MCP tell -------------------------------------------------------------

def per_day(points: list[dict], value) -> float | None:
    """The growth a day of value(point): the median of the slopes between every two points at least MIN_APART apart
    (Theil-Sen); None with fewer than MIN_POINTS points."""
    if len(points) < MIN_POINTS:
        return None
    slopes = [(value(b) - value(a)) * DAY / (b["t"] - a["t"])
              for i, a in enumerate(points) for b in points[i + 1:] if b["t"] - a["t"] >= MIN_APART]
    return statistics.median(slopes) if slopes else None


def growth(points: list[dict], now: float) -> dict:
    """The growth a day over the last WINDOW_DAYS: {database, attachments, total} in bytes (None with fewer than
    MIN_POINTS points), the points and the days it is measured on."""
    window = [p for p in points if p["t"] >= now - WINDOW_DAYS * DAY]
    days = round((window[-1]["t"] - window[0]["t"]) / DAY) + 1 if window else 0
    db = per_day(window, lambda p: p["db"])
    att = per_day(window, lambda p: p["at"])
    return {"database": round(db) if db is not None else None, "attachments": round(att) if att is not None else None,
            "total": round(db + att) if db is not None and att is not None else None,
            "points": len(window), "days": days, "short": days < WINDOW_DAYS}


def forecast(grown: dict, disk: dict | None, db_on_disk: bool, now: float) -> dict:
    """The day the disk is full: {full (ISO day or None), days, by (instance: its growth; disk: the disk's own
    forecast, all it holds), reason (few, no_disk, stale, not_growing, far)}."""
    if disk is None:
        return {"full": None, "days": None, "by": None, "reason": "no_disk"}
    if disk.get("stale"):
        return {"full": None, "days": None, "by": None, "reason": "stale"}
    found = []
    pace = grown["attachments"]
    if pace is not None and db_on_disk:
        pace += grown["database"] or 0
    if pace is not None and pace > 0 and disk.get("free") is not None:
        found.append((disk["free"] / pace, "instance"))
    own = disk.get("full")
    if own:
        days = (datetime.date.fromisoformat(own) - datetime.date.fromtimestamp(now)).days
        found.append((max(days, 0), "disk"))
    if not found:
        return {"full": None, "days": None, "by": None, "reason": "few" if pace is None else "not_growing"}
    days, by = min(found)
    if days > 100 * 366:
        return {"full": None, "days": None, "by": None, "reason": "far"}
    full = datetime.date.fromtimestamp(now) + datetime.timedelta(days=int(days))
    return {"full": full.isoformat(), "days": int(days), "by": by, "reason": None}


def grower(grown: dict, db_on_disk: bool) -> str:
    """What grows the most of what is on the disk: database or attachments."""
    db = (grown["database"] or 0) if db_on_disk else 0
    return "database" if db > (grown["attachments"] or 0) else "attachments"


def space_causes(points: list[dict], disk: dict | None, db_on_disk: bool, threshold: float, now: float) -> list[dict]:
    """The cause «Spazio» (UX-018 §3): the disk that holds the instance over the Options' disk warning, or full
    within FULL_WITHIN days by the forecast. From the points kept and the disk's last record: a day not read is
    what was read last, never a new cause."""
    if disk is None or disk.get("stale"):
        return []
    grown = growth(points, now)
    found = forecast(grown, disk, db_on_disk, now)
    percent = disk.get("percent")
    over = percent is not None and percent >= threshold
    soon = found["full"] is not None and found["days"] <= FULL_WITHIN
    if not over and not soon:
        return []
    what = grower(grown, db_on_disk)
    return [{"kind": "space", "percent": percent, "threshold": threshold, "over": over,
             "full": found["full"] if soon else None, "days": found["days"] if soon else None, "by": found["by"],
             "grows": what, "per_day": grown[what], "disk": disk.get("kind"), "section": "space"}]


def space_view(points: list[dict], state: dict, disk: dict | None, db_on_disk: bool, where: str, threshold: float,
               now: float) -> dict:
    """The section «Spazio»: the last sizes, the growth a day, the disk and its forecast, the daily points of the
    days kept (at most 300: the last of each group past that)."""
    last = points[-1] if points else None
    grown = growth(points, now)
    shown = points
    if len(points) > 300:
        width = -(-len(points) // 300)
        shown = [points[min(i + width, len(points)) - 1] for i in range(0, len(points), width)]
    return {"source": state.get("state"),
            "read_at": state.get("at"), "measured": last["t"] if last else None,
            "database": last["db"] if last else None, "attachments": last["at"] if last else None,
            "files": last["n"] if last else None, "since": points[0]["t"] if points else None,
            "growth": grown, "grows": grower(grown, db_on_disk) if grown["total"] is not None else None,
            # a database on another machine does not fill this disk
            "database_here": db_on_disk, "where": where,
            "disk": {**disk, "threshold": threshold} if disk is not None else None,
            "forecast": forecast(grown, disk, db_on_disk, now),
            "points": [{"t": p["t"], "database": p["db"], "attachments": p["at"]} for p in shown]}
