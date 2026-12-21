# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""How long each block of a recipe (recipeops.py) took, run after run, and
how long the next run is expected to take.

A run writes the seconds of its blocks in its line of the recipe's history
("times"). A block that runs in a machine has a history of its own
(<recipe>.<block>, buildhistory.py) with its phases: sources, machine,
virtualenv, each step; they are read from there, not written twice.

The forecast of a block is the median of its last KEEP successes, on the
machine that will do it when it has any there: an order of magnitude. An
approval is a person's time: noted, never forecast. The whole run is the
longest way through its blocks, those side by side counted once."""

from __future__ import annotations

import datetime
import statistics
from dataclasses import dataclass, field

from . import buildhistory, flows
from .jobs import SUCCESS, duration_text

KEEP = buildhistory.KEEP


@dataclass
class Took:
    seconds: float
    status: str = SUCCESS
    # a run block's phases: {label: seconds}, in their order
    parts: dict[str, float] = field(default_factory=dict)
    machine: str = ""


def lasted(entry: dict) -> float | None:
    """The seconds of a line of a history, from its start to its end."""
    try:
        start, end = (datetime.datetime.fromisoformat(entry[k]) for k in ("started", "finished"))
    except (KeyError, TypeError, ValueError):
        return None
    return max(0.0, (end - start).total_seconds())


def of_run(entry: dict, children: dict[str, list[dict]]) -> dict[str, Took]:
    """{block: Took} of a run; children: the histories of the run blocks."""
    times = entry.get("times") or {}
    out = {b: Took(float(t["seconds"]), str(t["status"])) for b, t in times.items()}
    for block, entries in children.items():
        # a version is of one run only
        mine = next((e for e in reversed(entries) if e.get("version") == entry.get("version")), None)
        seconds = lasted(mine) if mine else None
        if seconds is None:
            continue
        took = out.setdefault(block, Took(seconds, str(mine.get("status") or "")))
        took.parts = {p["label"]: float(p["seconds"]) for p in mine.get("phases") or []}
        took.machine = str(mine.get("machine") or "")
    return out


def expected(runs: list[dict[str, Took]], machine: str = "", never: tuple = ()) -> dict[str, Took]:
    """{block: what it takes, usually}, of those that ever succeeded; runs:
    of_run of each, oldest first; never: the blocks not forecast."""
    good: dict[str, list[Took]] = {}
    for run in runs:
        for block, took in run.items():
            if took.status == SUCCESS and block not in never:
                good.setdefault(block, []).append(took)
    out = {}
    for block, all_of_them in good.items():
        last = ([t for t in all_of_them if t.machine == machine] or all_of_them)[-KEEP:]
        parts: dict[str, list[float]] = {}
        for took in last:
            for label, seconds in took.parts.items():
                parts.setdefault(label, []).append(seconds)
        out[block] = Took(statistics.median(t.seconds for t in last),
                          parts={k: statistics.median(v) for k, v in parts.items()}, machine=last[-1].machine)
    return out


def whole(graph: "flows.Flow", expect: dict[str, Took], blocks: set[str]) -> tuple[float, list[str]]:
    """(seconds, the blocks not known) of a run that does these blocks."""
    ends: dict[str, float] = {}
    for block in flows.order(graph):
        took = expect[block].seconds if block in blocks and block in expect else 0.0
        ends[block] = max((ends[a] for a in graph.before(block)), default=0.0) + took
    return max(ends.values(), default=0.0), [b for b in graph.blocks if b in blocks and b not in expect]


def said(seconds: float, unknown: list[str]) -> str:
    """"about 2 min 10 s", and which blocks are not in it."""
    if not seconds:
        return "not known yet"
    return f"about {duration_text(round(seconds))}" + (f", without {', '.join(unknown)}" if unknown else "")


def table(order: list[str], entries: list[dict], runs: list[dict[str, Took]],
          expect: dict[str, Took]) -> tuple[list[str], list[list[str]]]:
    """(columns, rows) of the page: a row for each block and, under it, each
    phase; a column for each run, the newest first."""
    def cell(took: Took | None, label: str = "") -> str:
        if took is None or (label and label not in took.parts):
            return "–"
        text = duration_text(round(took.parts[label] if label else took.seconds))
        return text if label or took.status == SUCCESS else f"{text} ({took.status})"

    newest = list(zip(entries, runs))[::-1]
    columns = ["Block", "Forecast", *(f"{e.get('version')} {e.get('kind')}" for e, _ in newest)]
    rows = []
    for block in order:
        rows.append([block, cell(expect.get(block)), *(cell(r.get(block)) for _, r in newest)])
        labels = list(dict.fromkeys(p for _, r in newest if block in r for p in r[block].parts))
        rows += [[f"\u2003{label}", cell(expect.get(block), label), *(cell(r.get(block), label) for _, r in newest)]
                 for label in labels]
    total = [lasted(e) for e, _ in newest]
    rows.append(["The whole run", "", *(duration_text(round(s)) if s is not None else "–" for s in total)])
    return columns, rows
