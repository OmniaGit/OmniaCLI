# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Odoo's own profiler driven from the monitor of an instance (AD-019,
«Dettaglio di una pagina e profilazione»), for the machine's admins only.

Odoo 15 and later save in ir_profile each request of the sessions whose user
switched profiling on in Odoo's debug menu, while the database's window is
open: the parameter base.profiling_enabled_until, a UTC time. OmniaCLI:

- opens the window for 15 or 30 minutes, and closes it (puts the parameter
  back as it was before, or ends it now when it was already open before), by
  the root helper's pg-profiling (composehelper.PROFILING_SET and _DELETE),
  the only write; a venv's database by psql as Odoo connects;
- reads the window and the profiles of the last 7 days by fixed READ ONLY
  queries (pg-profiles), on demand: the profiles hold the customer's data
  (their URL, their SQL), they are never kept here and never answered to a
  workspace's people;
- keeps in profiling.json (600, beside the instance's history) who opened
  the window, until when, and the parameter's value before: no customer
  data.

A user who switched profiling on keeps it until the time the window had then
(Odoo keeps it in the session), even if the window is closed before: the page
says so.
"""

from __future__ import annotations

import datetime
import json
import os
import time
from pathlib import Path

from . import odoolog, ops, pgreport
from .composehelper import profiles_query, profiling_query
from .jobs import JobFailed

FILE = "profiling.json"
MINUTES = (15, 30)
TIMEOUT = 20  # the whole command; the statements stop at 10 s, the connection at 5 s
CONNECT = "connect_timeout=5"
SHOWN = 20  # the profiles of a page listed, the newest first
QUERIES = 3  # the slowest queries of each, cut at 300 characters by the query itself
# the profiler is in Odoo from 15, the count of the queries of a profile (sql_count, which the list reads) from 16:
# Odoo 15 is said as one without (measured on odoo:15.0, 01/12/2026)
FIRST_MAJOR = 16
# why there is no list: a sentence each
NO_PROFILER = "no_profiler"  # Odoo before 16: no ir_profile, or one without sql_count
UNREADABLE = "unreadable"


class NoProfiler(Exception):
    """The database has no ir_profile (an Odoo before 15) or one without sql_count (Odoo 15)."""


def utc_text(t: float) -> str:
    """A time as Odoo writes and compares the window's end: «2026-11-30 10:15:00», UTC."""
    return datetime.datetime.fromtimestamp(int(t), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def utc_time(text) -> int | None:
    """The time of «2026-11-30 10:15:00» (Odoo's, UTC; microseconds and a T allowed); None when it is not one."""
    try:
        found = datetime.datetime.fromisoformat(str(text).strip().replace("T", " ")[:19])
    except ValueError:
        return None
    return int(found.replace(tzinfo=datetime.timezone.utc).timestamp())


def answer(out: str) -> dict:
    if 'relation "ir_profile" does not exist' in out or 'column "sql_count" does not exist' in out:
        raise NoProfiler()
    for line in out.splitlines():
        if line.startswith("{"):
            found = json.loads(line)
            if isinstance(found, dict):
                return found
    raise JobFailed(f"the database did not answer: {' | '.join(out.splitlines()[-2:])[:300]}")


async def _run(instance, action: str, argument: str | None, query: str) -> dict:
    """One fixed statement on the instance's database: the root helper's action for a compose project, psql as Odoo
    connects for a venv."""
    cmd, env = pgreport._command(instance, action, *([argument] if argument else []))
    if env is None:
        code, out = await ops.capture(cmd, timeout=TIMEOUT)
    else:
        code, out = await ops.capture([*cmd, "-X", "-At", "-q", "-v", "ON_ERROR_STOP=1", "-d", CONNECT, "-c", query],
                                      env=env, timeout=TIMEOUT)
    if code:
        answer(out)  # NoProfiler when it is that
        raise JobFailed(f"the database cannot be read: {out[-300:]}")
    return answer(out)


async def ask_profiles(instance, ids: list[int] | None = None) -> dict:
    """The window and the profiles of 7 days ([id, created, name, seconds, queries], the newest first), or with ids
    the slowest queries of those ([id, ms, query])."""
    text = ",".join(str(int(i)) for i in ids or ())
    return await _run(instance, "pg-profiles", text or None, profiles_query(text))


async def set_window(instance, until: str) -> dict:
    """The window opened until a UTC time (2026-11-30T10:15:00), or its parameter taken away (-): {before, until}."""
    return await _run(instance, "pg-profiling", until, profiling_query(until))


class Profiling:
    """The profiling windows OmniaCLI opened, one file per instance beside its history."""

    def __init__(self, history):
        self.history = history

    def _path(self, key: str) -> Path:
        return self.history.folder(key) / FILE

    def load(self, key: str) -> dict:
        try:
            found = json.loads(self._path(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def save(self, key: str, state: dict) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(state, out, separators=(",", ":"))
        os.replace(tmp, path)

    async def open(self, instance, minutes: int, who: str, path: str | None = None, now: float | None = None) -> dict:
        """The window opened for minutes (15 or 30) from now: {until (time), before}."""
        if minutes not in MINUTES:
            raise ValueError(f"The profiling lasts {' or '.join(map(str, MINUTES))} minutes")
        now = now if now is not None else time.time()
        until = int(now) + minutes * 60
        await ask_profiles(instance)  # NoProfiler before Odoo 16: nothing is written
        found = await set_window(instance, utc_text(until).replace(" ", "T"))
        kept = self.load(instance.key)
        before = found.get("before")
        # opened again while OmniaCLI's own window is the parameter (still open, or ended by itself and never closed):
        # the value before is still the one of the first opening
        if kept.get("until") and not kept.get("closed") and before == utc_text(kept["until"]):
            before = kept.get("before")
        state = {"until": until, "before": before, "by": who, "at": int(now), "minutes": minutes,
                 **({"path": path} if path else {})}
        self.save(instance.key, state)
        return {"until": until, "before": before}

    async def close(self, instance, who: str, now: float | None = None) -> dict:
        """The window closed now: the parameter as it was before the opening (taken away when there was none), or,
        when it was already open before it or OmniaCLI did not open it, its end now."""
        now = now if now is not None else time.time()
        await ask_profiles(instance)  # NoProfiler before Odoo 16: nothing is written
        kept = self.load(instance.key)
        before = kept.get("before") if kept.get("until") else None
        before_time = utc_time(before) if before else None
        if kept.get("until") and before is None:
            target = "-"
        elif kept.get("until") and before_time is not None and before_time <= now:
            target = utc_text(before_time).replace(" ", "T")
        else:
            target = utc_text(now).replace(" ", "T")
        found = await set_window(instance, target)
        self.save(instance.key, {**kept, "closed": int(now), "closed_by": who, "until": min(int(now), kept.get("until")
                                                                                             or int(now))})
        return {"until": utc_time(found.get("until")) if found.get("until") else None, "removed": target == "-"}

    async def view(self, instance, path: str | None, web_url: str | None = None, now: float | None = None) -> dict:
        """What the page tells: the window (open, until, who opened it here), the major version of Odoo and, for a
        page's path, its profiles of 7 days, the newest first, at most SHOWN, each with its slowest queries and the
        address of Odoo's speedscope view; source: None, no_profiler, unreadable (with the reason)."""
        now = now if now is not None else time.time()
        kept = self.load(instance.key)
        mine = {k: kept.get(k) for k in ("by", "at", "minutes", "closed", "closed_by") if kept.get(k) is not None}
        try:
            found = await ask_profiles(instance)
        except NoProfiler:
            return {"source": NO_PROFILER, "open": False, "until": None, "opened": mine or None, "profiles": []}
        except (JobFailed, OSError, ValueError) as exc:
            return {"source": UNREADABLE, "why": str(exc)[:300], "open": False, "until": None, "opened": mine or None,
                    "profiles": []}
        major = _major(found.get("version"))
        until = utc_time(found.get("until")) if found.get("until") else None
        db_now = utc_time(found.get("now")) or int(now)
        opened = bool(until and until > db_now)
        rows = [r for r in found.get("profiles") or [] if isinstance(r, list) and len(r) == 5]
        if path:
            rows = [r for r in rows if odoolog.normalised(str(r[2] or "")) == path]
        rows = rows[:SHOWN]
        slow: dict[int, list] = {}
        if rows:
            try:
                for pid, ms, query in (await ask_profiles(instance, [r[0] for r in rows])).get("queries") or []:
                    slow.setdefault(int(pid), []).append({"ms": ms, "query": query})
            except (JobFailed, OSError, ValueError, TypeError):
                slow = {}
        base = (web_url or "").rstrip("/")
        profiles = [{"id": int(r[0]), "created": r[1], "name": r[2], "seconds": float(r[3]) if r[3] is not None else None,
                     "queries": r[4], "slowest": slow.get(int(r[0]), [])[:QUERIES],
                     # Odoo's own view at the instance's address; without one, its path only
                     "speedscope": f"{base}/web/speedscope/{int(r[0])}" if base else None,
                     "speedscope_path": f"/web/speedscope/{int(r[0])}"} for r in rows]
        return {"source": None if major is None or major >= FIRST_MAJOR else NO_PROFILER, "major": major,
                "open": opened, "until": until, "opened": mine or None,
                # 16 to 18 show the speedscope of a profile only while the window is open (web/controllers/profiling.py)
                "speedscope_open_only": major is not None and major <= 18, "profiles": profiles}


def _major(version) -> int | None:
    text = str(version or "").removeprefix("saas~")
    head = text.split(".", 1)[0]
    return int(head) if head.isdigit() else None
