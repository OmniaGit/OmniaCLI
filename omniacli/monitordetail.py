# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The detail of a row of «Le 10 pagine più lente» of an instance's monitor
(AD-019, «Dettaglio di una pagina e profilazione»): for that normalised path
over the period chosen, its calls hour by hour, the distribution of its
times (the 12 classes of odoolog), its slowest calls with their time, their
duration, their time in SQL and their queries (the perf_info of Odoo's access
line), and the split by #model.method that Odoo 19 writes after an RPC.

Read from the "pages" records of the history (each hour's PAGES_KEPT worst
pages) and from the hour in course kept in the log's cursor: no line of the
log, no query string, no address, no text of the customer's (the path is
normalised as the table's). An hour in which the path was not among the
PAGES_KEPT worst is told as not kept, never as 0.
"""

from __future__ import annotations

import re

from . import odoolog
from .instancemonitor import PERIODS

SLOWEST_CALLS = 10
# a path as the table gives it (odoolog.normalised): its safe alphabet and <n>, <x>, <f>
PATH = re.compile(r"/[A-Za-z0-9/._~+<>-]{0,%d}" % (odoolog.PATH_MOST - 1))


def valid_path(path: str) -> bool:
    return bool(path) and len(path) <= odoolog.PATH_MOST and bool(PATH.fullmatch(path))


def page_detail(pages: list[dict], open_hours: dict, path: str, period: str, now: float) -> dict:
    """The detail of path over period: {path, not_odoo, period, count, mean, max, median, p95, classes (12),
    edges, hours: [{t, count (None: not among the hour's kept pages)}], calls: [{t, seconds, sql, queries}] the
    slowest first, methods: [{name, count, mean, max}] (the others summed under name "~"), not_kept: hours in which
    the path was not among the pages kept}."""
    if period not in PERIODS:
        raise ValueError(f"the period is one of {', '.join(PERIODS)}")
    since = now - PERIODS[period]
    by_hour: dict[int, dict] = {}
    for record in pages:
        if record["t"] + 3600 > since:
            by_hour[int(record["t"])] = record.get("p") or {}
    for hour, found in (open_hours or {}).items():
        if int(hour) + 3600 > since:
            by_hour[int(hour)] = odoolog.merge_pages(by_hour.get(int(hour), {}), found)
    total = odoolog.new_page()
    hours, calls, not_kept = [], [], 0
    first = int(since) // 3600 * 3600
    for hour in range(first, int(now) // 3600 * 3600 + 1, 3600):
        found = by_hour.get(hour)
        if found is None:
            hours.append({"t": hour, "count": None})  # no record of that hour: the log was not read then
            continue
        entry = found.get(path)
        if entry is None:
            # the pages of an hour are its PAGES_KEPT worst: fewer kept, a page not there had no request
            full = len(found) >= odoolog.PAGES_KEPT
            not_kept += 1 if full else 0
            hours.append({"t": hour, "count": None if full else 0})
            continue
        page = odoolog.page_of(entry)
        odoolog.merge_into({path: total}, {path: page})
        hours.append({"t": hour, "count": page[0]})
        calls += [{"t": hour + c[0], "ms": c[1], "sql": c[2], "queries": c[3]}
                  for c in (page[4][i:i + 4] for i in range(0, len(page[4]) - 3, 4))]
    calls.sort(key=lambda c: (-c["ms"], c["t"]))
    count, total_ms, most, classes, _calls, methods = total

    # the hours written before the detail have no classes: the times are told only when the classes hold every call
    partial = count - sum(classes)

    def within(value):
        # read in the classes (linear inside a class): never past the slowest call, which is known
        if partial:
            return None
        return min(value, round(most / 1000, 2)) if value is not None and count else value
    return {
        "path": path, "not_odoo": odoolog.not_odoo(path), "period": period, "now": int(now),
        "count": count, "mean": round(total_ms / count / 1000, 2) if count else None,
        "max": round(most / 1000, 2) if count else None,
        "median": within(odoolog.quantile(classes, 0.5)), "p95": within(odoolog.quantile(classes, 0.95)),
        "classes": classes, "edges": list(odoolog.EDGES), "unclassed": partial,
        "hours": hours, "not_kept": not_kept,
        "calls": [{"t": c["t"], "seconds": round(c["ms"] / 1000, 3), "sql": round(c["sql"] / 1000, 3),
                   "queries": c["queries"]} for c in calls[:SLOWEST_CALLS]],
        "methods": [{"name": name, "count": v[0], "mean": round(v[1] / v[0] / 1000, 2) if v[0] else None,
                     "max": round(v[2] / 1000, 2)}
                    for name, v in sorted(methods.items(), key=lambda kv: (kv[0] == odoolog.OTHERS, -kv[1][1], kv[0]))],
    }
