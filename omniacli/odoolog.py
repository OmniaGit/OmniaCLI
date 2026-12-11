# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the monitor of an instance counts in Odoo's log (UX-018, AD-019
slice 2): its requests with their times, and its errors, warnings, workers
stopped for memory, database out of memory, conflicts retried, API calls and
mail; only numbers, never a line, an address, a query string or a message.
The logins of Odoo's users are picked out on the way (Counter.logins,
odoologins.parse) for their own archive, never in the counts.

An access line is the record of logger werkzeug (Odoo 16-19) or
odoo.http.server (Odoo 20), its message as werkzeug writes it, and Odoo's
perf_info after it: the queries, the time in SQL and the rest, and from 18 a
fourth field (the cursor's mode, "-"); 19 and 20 may write "#model.method"
after the path of an RPC (slice 0):

    10.213.4.1 - - [26/Nov/2026 15:14:15] "POST /web/dataset/call_kw HTTP/1.1" 200 - 2 0.002 0.010

A request is counted at its end (its line is written then); its time is the
SQL time plus the rest, in one of the 12 classes of EDGES, so the median and
«1 in 20» of any period come from the classes summed, never from a mean of
medians. A request without times (log level above info for werkzeug, or
"- - -") is counted, not timed. The long ones that are not pages (the
websocket, the longpolling of 16) are not counted: they last as long as the
browser stays.

The times of Odoo's records are UTC: Odoo sets TZ=UTC for its process.
"""

from __future__ import annotations

import calendar
import re
import time
import urllib.parse

from . import odoologins

# the bounds of the 12 classes of a response's time, seconds; 1 s and 3 s are bounds: «slow» reads them exactly
EDGES = (0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0)
CLASSES = len(EDGES) + 1
TOP = 20.0  # the upper bound the last class is read up to
# the counts of a span: requests, failed (5xx), errors, warnings, workers stopped for memory, the database out of
# memory, conflicts retried, API calls, mail sent and bounced, lines read
# ac: the access lines, a health check and the monitor's own check too (they say the log level writes them)
COUNTS = ("rq", "rf", "e", "w", "k", "dbo", "s", "a", "ms", "mb", "ln", "tm", "ac")
PAGES_KEPT = 50  # the worst pages of an hour kept (AD-019 19.5)
PATH_MOST = 120  # characters of a page's path kept
# the detail of a page (AD-019 «Dettaglio di una pagina e profilazione»): with its count, its total and its most, each
# page of an hour keeps its 12 classes; the hour in course keeps for each page its CALLS_OPEN slowest calls
# ([second of the hour, ms, ms in SQL, queries] each, flat) and its split by #model.method; an hour written keeps
# them for its CALLS_FULL slowest pages only, the rows of the table (the history's cap, AD-019 19.5)
CALLS_OPEN = 10
CALLS_FULL = 10
CALLS_FEW = 0
METHODS_KEPT = 3  # the model.method of a page kept, by their time; the others summed under OTHERS
OTHERS = "~"
# a name of the code: model (lower case, dotted) and method; METHOD_MOST characters at most
_METHOD = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*\.[a-z_][a-z0-9_]*")
METHOD_MOST = 64
# the endpoints whose #model.method is the RPC's own (Odoo 19): the only ones read
RPC_PATHS = ("/xmlrpc/", "/jsonrpc", "/web/dataset/call_kw", "/web/dataset/call_button", "/json/2/")
# an address scanned by bots looking for another program (Carlo, 30/11/2026: it stays, said «non di Odoo»)
_NOT_ODOO = re.compile(r"\.php\d?(?:/|$)", re.I)

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_HEAD = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ \d+ ([A-Z]+) (\S+) (\S+): ?(.*)")
ACCESS_LOGGERS = ("werkzeug", "odoo.http.server")
_ACCESS = re.compile(
    r'\S+ \S+ \S+ \[[^\]]*\] "(\S+) (\S+)(?: [^"]*)?" (\d{3}|-) \S+'
    r'(?: (\d+|-) (\d+(?:\.\d+)?|-) (\d+(?:\.\d+)?|-)(?: \S+)?)?\s*\Z')
# Odoo 19 writes a WARNING on every XML-RPC and JSON-RPC call (slice 0): counted among the API calls, not the warnings
DEPRECATION_LOGGERS = ("odoo.addons.rpc.controllers.xmlrpc", "odoo.addons.rpc.controllers.jsonrpc")
API_PATHS = ("/xmlrpc/", "/jsonrpc", "/json/2/")
NOT_PAGES = ("/websocket", "/longpolling/")
_KILLED = re.compile(r"virtual memory limit|server memory limit", re.I)
# what Odoo logs when its PostgreSQL ran out of memory, or was killed for it and restarts
_DB_MEMORY = re.compile(r"out of memory|terminating connection because of crash of another server process"
                        r"|the database system is in recovery mode", re.I)
_TRIES = re.compile(r"\btries left\b")
_SENT = re.compile(r"Mail \(mail\.mail\) .* successfully sent")
_BOUNCE = re.compile(r"\ARouting mail .*\bbounce", re.I)
# a page's path: the parts that are a record's number or a token become <n> and <x>
_NUMBER = re.compile(r"\d+")
_TOKEN = re.compile(r"(?=[^/]*\d)[A-Za-z0-9_-]{16,}|[0-9a-fA-F]{8,}(?:-[0-9a-fA-F]{4,}){0,4}")
_UNSAFE = re.compile(r"[^A-Za-z0-9/._~+-]")
_SLUG = re.compile(r"[A-Za-z0-9_.~+-]*[A-Za-z][A-Za-z0-9_.~+-]*-\d+")
_LETTERS = re.compile(r"[A-Za-z]{16,}")
_FIELD = re.compile(r"[a-z][a-z_]*(?:<n>)?")
# what is no page of a person: a health check, the monitor's own check (monitor.PROBE), their WARNING too
HEALTH = ("/web/health",)
PROBE = "omniacli-monitor"
# Odoo's own warning for an argument a route does not take (a health check of a balancer with its own query string)
_IGNORED_ARGS = re.compile(r"> called ignoring args ")


def time_class(seconds: float) -> int:
    for i, edge in enumerate(EDGES):
        if seconds <= edge:
            return i
    return len(EDGES)


def over(classes: list[int], edge: float) -> int:
    """The requests above a bound of EDGES."""
    return sum(classes[EDGES.index(edge) + 1:])


def quantile(classes: list[int], share: float) -> float | None:
    """The time under which share of the timed requests are, read in their
    classes (linear inside the class); None with none."""
    total = sum(classes or ())
    if not total:
        return None
    wanted, seen = share * total, 0
    for i, count in enumerate(classes):
        # strictly past: with 5 of 100 over 5 s, «1 in 20 over» is 5 s, not the bound under them
        if count and seen + count > wanted:
            low = EDGES[i - 1] if i else 0.0
            high = EDGES[i] if i < len(EDGES) else TOP
            return round(low + (high - low) * (wanted - seen) / count, 2)
        seen += count
    return TOP


def add_classes(into: list[int], other) -> list[int]:
    if not isinstance(other, list) or len(other) != CLASSES:
        return into
    return [a + (b if isinstance(b, int) else 0) for a, b in zip(into, other)]


def normalised(target: str) -> str:
    """A page's path as the monitor keeps it, with no text of the customer's (a workspace's admin reads it): no
    query string, no #model.method, %xx decoded before anything is decided; a number <n>, a token or a word of 16
    letters or more <x>, a slug with its record (mario-rossi-23) <x>-<n>, a file's name after /web/content/<id>/
    and /web/image/<model>/<id>/<field>/ <f>; at most PATH_MOST characters of a safe alphabet."""
    path = urllib.parse.unquote(target.split("?", 1)[0].split("#", 1)[0], errors="replace")
    if "://" in path:
        path = "/" + path.split("://", 1)[1].partition("/")[2]
    parts = []
    for part in path.split("/"):
        part = _UNSAFE.sub("_", part)
        if _SLUG.fullmatch(part):
            parts.append("<x>-<n>")
            continue
        part = _LETTERS.sub("<x>", part)
        part = _TOKEN.sub("<x>", part)
        parts.append(_NUMBER.sub("<n>", part))
    parts = _without_file(parts)
    found = "/".join(parts) or "/"
    return found[:PATH_MOST]


def _without_file(parts: list[str]) -> list[str]:
    """/web/content/…<id>/<anything> and /web/image/<model>/<id>/<field>/<anything>: the rest is a file's name."""
    if parts[:3] == ["", "web", "content"] and "<n>" in parts[3:]:
        cut = parts.index("<n>", 3) + 1
        return parts[:cut] + (["<f>"] if len(parts) > cut else [])
    if parts[:3] == ["", "web", "image"] and "<n>" in parts[3:]:
        at = parts.index("<n>", 3) + 1
        # its field (image_128, avatar_<n>, datas), when the part after the id is one; else the file's name
        if len(parts) > at and _FIELD.fullmatch(parts[at]):
            at += 1
        return parts[:at] + (["<f>"] if len(parts) > at else [])
    return parts


def empty_tally() -> dict:
    return {**{name: 0 for name in COUNTS}, "h": [0] * CLASSES, "kt": [], "pages": {}}


def moment(text: str) -> int | None:
    try:
        return calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


class Counter:
    """The counts of Odoo's records by span of `span` seconds: feed it lines,
    read the spans it touched."""

    def __init__(self, span: int = 300):
        self.span = span
        self.spans: dict[int, dict] = {}
        # {hour: {path: [requests, total ms, most ms]}}
        self.hours: dict[int, dict] = {}
        self.newest: int | None = None  # the time of the last record read
        # the logins read ({t, ok, login, ip}: odoologins.parse), kept apart from the counts by their reader
        self.logins: list[dict] = []

    def tally(self, start: int) -> dict:
        return self.spans.setdefault(start, empty_tally())

    def line(self, raw: str) -> None:
        head = _HEAD.match(_ANSI.sub("", raw))
        if not head:
            return  # a line of a record (a traceback) or Docker's: its head counted it
        when = moment(head.group(1))
        if when is None:
            return
        level, logger, message = head.group(2), head.group(4), head.group(5)
        self.newest = max(self.newest or when, when)
        tally = self.tally(when // self.span * self.span)
        tally["ln"] += 1
        if logger in ACCESS_LOGGERS:
            self.access(tally, when, message)
        elif logger == odoologins.LOGGER:
            event = odoologins.parse(logger, message, when)
            if event is not None:
                self.logins.append(event)
        if level in ("ERROR", "CRITICAL"):
            tally["e"] += 1
        elif level == "WARNING" and logger not in DEPRECATION_LOGGERS and not _IGNORED_ARGS.search(message):
            tally["w"] += 1
        if _KILLED.search(message):
            tally["k"] += 1
            if len(tally["kt"]) < 10:
                tally["kt"].append(when)
        elif _DB_MEMORY.search(message):
            tally["dbo"] += 1
        if _TRIES.search(message):
            tally["s"] += 1
        if logger.startswith("odoo.addons.mail"):
            if _SENT.search(message):
                tally["ms"] += 1
            elif _BOUNCE.search(message):
                tally["mb"] += 1

    def access(self, tally: dict, when: int, message: str) -> None:
        found = _ACCESS.match(message)
        if not found:
            return
        target, status = found.group(2), found.group(3)
        tally["ac"] += 1
        if target.startswith(NOT_PAGES) or status == "101" or target.split("?", 1)[0] in HEALTH or PROBE in target:
            return
        tally["rq"] += 1
        if status.isdigit() and status.startswith("5"):
            tally["rf"] += 1
        if target.startswith(API_PATHS):
            tally["a"] += 1
        sql, rest = found.group(5), found.group(6)
        if sql in (None, "-") or rest in (None, "-"):
            return
        seconds = float(sql) + float(rest)
        tally["tm"] += 1
        cls = time_class(seconds)
        tally["h"][cls] += 1
        hour = when // 3600 * 3600
        queries = found.group(4)
        path = normalised(target)
        pages = self.hours.setdefault(hour, {})
        page = pages.setdefault(path, new_page())
        add_call(page, when - hour, int(seconds * 1000), int(float(sql) * 1000),
                 int(queries) if queries and queries.isdigit() else 0, cls, method_of(target, path))


def merge(into: dict, other: dict) -> dict:
    """Two tallies of the same span summed (what was read before and now)."""
    found = {name: int(into.get(name) or 0) + int(other.get(name) or 0) for name in COUNTS}
    found["h"] = add_classes(add_classes([0] * CLASSES, into.get("h")), other.get("h"))
    found["kt"] = (list(into.get("kt") or []) + list(other.get("kt") or []))[:10]
    return found


def not_odoo(path: str) -> bool:
    """An address of another program (a .php a bot tries): the server spent the time on it all the same."""
    return bool(_NOT_ODOO.search(path or ""))


def method_of(target: str, path: str) -> str | None:
    """The model.method Odoo 19 writes after the path of an RPC (#sale.order.action_confirm), when the path does not
    say it already (/web/dataset/call_kw/sale.order/action_confirm#sale.order.action_confirm): a name of the code,
    never a value."""
    if "#" not in target or not target.split("#", 1)[0].split("?", 1)[0].startswith(RPC_PATHS):
        return None
    found = target.rsplit("#", 1)[1]
    if not _METHOD.fullmatch(found) or len(found) > METHOD_MOST:
        return None
    model, _, method = found.rpartition(".")
    if path.endswith(f"/{model}/{method}") or path.endswith(f"/{found}"):
        return None
    return found


def new_page() -> list:
    """A page of an hour: [requests, total ms, most ms, its 12 classes, its slowest calls flat, {model.method: [
    requests, total ms, most ms]}]."""
    return [0, 0, 0, [0] * CLASSES, [], {}]


def page_of(entry) -> list:
    """A page as kept (a record of before slice 2's detail has its first three numbers only), whole."""
    entry = list(entry or ())
    count, total, most = (int(v or 0) for v in (entry + [0, 0, 0])[:3])
    classes = entry[3] if len(entry) > 3 and isinstance(entry[3], list) else []
    classes = [int(v) if isinstance(v, int) else 0 for v in classes[:CLASSES]] + [0] * max(0, CLASSES - len(classes))
    calls = entry[4] if len(entry) > 4 and isinstance(entry[4], list) else []
    calls = [int(v) if isinstance(v, int) else 0 for v in calls[:len(calls) // 4 * 4]]
    methods = entry[5] if len(entry) > 5 and isinstance(entry[5], dict) else {}
    methods = {str(k): [int(x or 0) for x in (list(v) + [0, 0, 0])[:3]] for k, v in methods.items()
               if isinstance(v, list)}
    return [count, total, most, classes, calls, methods]


def _calls(flat: list) -> list[tuple]:
    return [tuple(flat[i:i + 4]) for i in range(0, len(flat) - 3, 4)]


def _slowest_calls(calls: list[tuple], most: int) -> list[int]:
    ranked = sorted(calls, key=lambda c: (-c[1], c[0]))[:most]
    return [v for c in ranked for v in c]


def _cut_methods(methods: dict) -> dict:
    if len(methods) <= METHODS_KEPT:
        return methods
    ranked = sorted(((k, v) for k, v in methods.items() if k != OTHERS), key=lambda kv: (-kv[1][1], kv[0]))
    kept = dict(ranked[:METHODS_KEPT - 1])
    rest = [v for _, v in ranked[METHODS_KEPT - 1:]] + ([methods[OTHERS]] if OTHERS in methods else [])
    kept[OTHERS] = [sum(v[0] for v in rest), sum(v[1] for v in rest), max(v[2] for v in rest)]
    return kept


def add_call(page: list, second: int, ms: int, sql_ms: int, queries: int, cls: int, method: str | None) -> None:
    page[0] += 1
    page[1] += ms
    page[2] = max(page[2], ms)
    page[3][cls] += 1
    page[4] = _slowest_calls(_calls(page[4]) + [(second, ms, sql_ms, queries)], CALLS_OPEN)
    if method:
        found = page[5].setdefault(method, [0, 0, 0])
        found[0] += 1
        found[1] += ms
        found[2] = max(found[2], ms)
        page[5] = _cut_methods(page[5])


def merge_pages(into: dict, other: dict) -> dict:
    """Two hours' pages of the same hour summed (what was read before and now), or the hours of a period merged
    (a call's second is then of its own hour: the detail reads the hours one by one)."""
    return merge_into({path: page_of(v) for path, v in (into or {}).items()}, other)


def merge_into(found: dict, other: dict) -> dict:
    """merge_pages() into found itself, its pages whole (page_of): the hours of a period merged one after the other."""
    for path, entry in (other or {}).items():
        add = page_of(entry)
        page = found.setdefault(path, new_page())
        page[0] += add[0]
        page[1] += add[1]
        page[2] = max(page[2], add[2])
        page[3] = [a + b for a, b in zip(page[3], add[3])]
        page[4] = _slowest_calls(_calls(page[4]) + _calls(add[4]), CALLS_OPEN)
        for name, (count, total, most) in add[5].items():
            m = page[5].setdefault(name, [0, 0, 0])
            m[0] += count
            m[1] += total
            m[2] = max(m[2], most)
        page[5] = _cut_methods(page[5])
    return found


def compact(page: list) -> list:
    """A page as an hour's record writes it: its classes without their zeros at the end, no empty split."""
    classes = list(page[3])
    while classes and not classes[-1]:
        classes.pop()
    found = [page[0], page[1], page[2], classes, page[4]]
    return found + [page[5]] if page[5] else found


def kept(pages: dict) -> dict:
    """The pages of an hour as it is written: the PAGES_KEPT worst with their classes; the slowest calls (CALLS_OPEN)
    and the split by model.method for its CALLS_FULL slowest pages only."""
    found = {}
    for i, (path, entry) in enumerate(worst({p: page_of(v) for p, v in (pages or {}).items()}).items()):
        page = page_of(entry)
        page[4] = _slowest_calls(_calls(page[4]), CALLS_OPEN if i < CALLS_FULL else CALLS_FEW)
        if i >= CALLS_FULL:
            page[5] = {}
        found[path] = compact(page)
    return found


def worst(pages: dict, most: int = PAGES_KEPT) -> dict:
    """The pages kept of an hour: the slowest on average, then the most asked."""
    ranked = sorted(pages.items(), key=lambda kv: (-(kv[1][1] / kv[1][0] if kv[1][0] else 0), -kv[1][0], kv[0]))
    return dict(ranked[:most])
