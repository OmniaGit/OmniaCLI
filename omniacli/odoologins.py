# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The logins of Odoo's users on an instance, read from Odoo's own log: who,
when, from which address, and whether it passed; kept apart from the
monitor's history, which keeps numbers only.

Odoo 16 to 20 write one INFO record of logger odoo.addons.base.models.res_users
for every login, from the web form and from RPC alike (an integration's
authenticate is a login too):

    Login successful for db:<db> login:<login> from <address>    (16, 18)
    Login failed for login:<login> from <address>                 (19, 20)

The address is the client's: behind a proxy Odoo takes it from
X-Forwarded-For when proxy_mode is on and the proxy sends X-Forwarded-Host
(odoo/http.py, Application.__call__); werkzeug's own access line keeps the
proxy's. With a log level above info nothing is written.

The login is what the person typed, the address what Odoo saw. A failed
login whose name holds a line break writes lines of its own choosing into
Odoo's log: such a name is cut at the break, and a line whose login holds
" from " (what a forged record ends with when Odoo appends the real
address) is counted as failed. A forged line cannot be told from a real one
otherwise: the counts trust Odoo's log as its Log page does.

The events are kept in <folder>/<server>/<role>/<day>.jsonl (UTC days,
folders 700, files 600), one JSON line each {t, ok, login, ip}, only added
to; days older than keep_days go. Nothing but these four fields is kept.

This module is shared as it is by the branches that read the log their own
way (instancelog.InstanceLog through odoolog.Counter, or a reader of their
own): it imports nothing of OmniaCLI.
"""

from __future__ import annotations

import datetime
import ipaddress
import json
import os
import re
import time
from pathlib import Path

LOGGER = "odoo.addons.base.models.res_users"
_LOGIN = re.compile(r"Login (successful|failed) for (?:db:\S* )?login:(.*) from (\S+)\s*\Z")
LOGIN_MOST = 120  # characters of a login kept
KEEP_DAYS = 90  # the days of logins kept
# the periods of the statistics, seconds
PERIODS = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400}
DEFAULT_PERIOD = "7d"
TOP = 20  # rows of each table
RECENT = 50  # the last logins listed
FAILED_ALERT = 10  # failed logins of an address in the period that mark it
_SEGMENT = re.compile(r"[A-Za-z0-9_.@-]{1,128}")
_DAY = re.compile(r"\d{4}-\d\d-\d\d\.jsonl")


def parse(logger: str, message: str, when: int) -> dict | None:
    """The event of a record of Odoo's log, or None: {t, ok, login, ip}."""
    if logger != LOGGER:
        return None
    found = _LOGIN.match(message)
    if not found:
        return None
    try:
        ip = str(ipaddress.ip_address(found.group(3)))
    except ValueError:
        return None
    login = found.group(2).split("\n", 1)[0].strip()[:LOGIN_MOST]
    ok = found.group(1) == "successful" and " from " not in login
    return {"t": int(when), "ok": ok, "login": login, "ip": ip}


def day_of(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%d")


class LoginArchive:
    """The logins of each instance, a file a day."""

    def __init__(self, root: Path, keep_days: int = KEEP_DAYS):
        self.root = Path(root)
        self.keep_days = keep_days

    def folder(self, key: str) -> Path:
        server, _, role = key.partition("/")
        if not _SEGMENT.fullmatch(server) or not _SEGMENT.fullmatch(role) or {server, role} & {".", ".."}:
            raise ValueError(f"not an instance: {key!r}")
        return self.root / server / role

    def add(self, key: str, events: list[dict], now: float | None = None) -> int:
        """Append events to their days' files; the days past keep_days go. The events written."""
        now = time.time() if now is None else now
        folder = self.folder(key)
        by_day: dict[str, list[str]] = {}
        for event in events:
            # a record dated in the future (a forged line) is not kept
            if event["t"] > now + 600:
                continue
            by_day.setdefault(day_of(event["t"]), []).append(json.dumps(
                {k: event[k] for k in ("t", "ok", "login", "ip")}, separators=(",", ":"), ensure_ascii=False))
        oldest = day_of(now - self.keep_days * 86400)
        written = 0
        for day, lines in sorted(by_day.items()):
            if day < oldest:
                continue
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(folder / f"{day}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as out:
                out.write("".join(line + "\n" for line in lines))
            written += len(lines)
        self.prune(key, now)
        return written

    def prune(self, key: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        oldest = day_of(now - self.keep_days * 86400)
        folder = self.folder(key)
        if not folder.is_dir():
            return
        for path in folder.iterdir():
            if _DAY.fullmatch(path.name) and path.name[:10] < oldest:
                path.unlink(missing_ok=True)

    def events(self, key: str, since: float, until: float | None = None) -> list[dict]:
        """The events of key from since (to until), oldest first."""
        until = time.time() if until is None else until
        folder = self.folder(key)
        if not folder.is_dir():
            return []
        first, last = day_of(since), day_of(until)
        found = []
        for path in sorted(folder.iterdir()):
            if not _DAY.fullmatch(path.name) or not first <= path.name[:10] <= last:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            for line in text.splitlines():
                try:
                    event = json.loads(line)
                    t = int(event["t"])
                except (ValueError, KeyError, TypeError):
                    continue
                if since <= t <= until:
                    found.append({"t": t, "ok": bool(event.get("ok")), "login": str(event.get("login") or ""),
                                  "ip": str(event.get("ip") or "")})
        found.sort(key=lambda e: e["t"])
        return found


def private(ip: str) -> bool:
    """An address of a private network or of this machine: not the Internet's."""
    try:
        found = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return found.is_private or found.is_loopback or found.is_link_local


def stats(events: list[dict], period: str, now: float | None = None) -> dict:
    """What the page, the REST API and MCP answer of the logins of a period: the totals, the logins by hour
    (24h) or by day, the people and the addresses with their counts, the addresses with many failures, the last
    logins. Each row of people and addresses: {ok, failed, first, last} and the other side's distinct count."""
    now = time.time() if now is None else now
    seconds = PERIODS[period]
    since = now - seconds
    events = sorted((e for e in events if since <= e["t"] <= now), key=lambda e: e["t"])
    step = 3600 if seconds <= 86400 else 86400
    start = int(since) // step * step
    buckets = {t: {"t": t, "ok": 0, "failed": 0} for t in range(start, int(now) + 1, step)}
    people: dict[str, dict] = {}
    addresses: dict[str, dict] = {}
    for e in events:
        bucket = buckets.get(e["t"] // step * step)
        if bucket is not None:
            bucket["ok" if e["ok"] else "failed"] += 1
        for table, name, other in ((people, e["login"], e["ip"]), (addresses, e["ip"], e["login"])):
            row = table.setdefault(name, {"ok": 0, "failed": 0, "first": e["t"], "last": e["t"], "_other": set()})
            row["ok" if e["ok"] else "failed"] += 1
            row["last"] = max(row["last"], e["t"])
            row["first"] = min(row["first"], e["t"])
            row["_other"].add(other)

    def rows(table: dict, name_key: str, other_key: str, order) -> list[dict]:
        found = [{name_key: name, "ok": r["ok"], "failed": r["failed"], "first": r["first"], "last": r["last"],
                  other_key: len(r["_other"])} for name, r in table.items()]
        found.sort(key=order)
        return found[:TOP]

    ok = sum(1 for e in events if e["ok"])
    return {
        "period": period, "since": int(since), "until": int(now), "step": step,
        "totals": {"ok": ok, "failed": len(events) - ok, "people": len({e["login"] for e in events if e["ok"]}),
                   "addresses": len({e["ip"] for e in events})},
        "series": [buckets[t] for t in sorted(buckets)],
        "people": rows(people, "login", "addresses", lambda r: (-r["ok"], -r["failed"], r["login"])),
        "addresses": [{**r, "private": private(r["ip"])}
                      for r in rows(addresses, "ip", "logins", lambda r: (-(r["ok"] + r["failed"]), r["ip"]))],
        "failing": [{**r, "private": private(r["ip"])}
                    for r in rows({k: v for k, v in addresses.items() if v["failed"] >= FAILED_ALERT},
                                  "ip", "logins", lambda r: (-r["failed"], r["ip"]))],
        "recent": [{**e, "private": private(e["ip"])} for e in reversed(events[-RECENT:])],
    }
