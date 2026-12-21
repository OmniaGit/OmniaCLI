# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Blocks and the lines between them, run: each block when those before it
have ended as its lines want, the ones with nothing between them together.
The flows (flows.py) and the recipes (recipeops.py) run on it."""

from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

from . import flows
from .jobs import SUCCESS, Job, JobFailed

# a block that is not of this run's stage: the lines after it go on as if it
# had succeeded
PASSED = "passed"
ENDED = (SUCCESS, PASSED, "failed", "interrupted", "stopped")


def line_holds(status: str, wanted: str) -> bool:
    if wanted == "success":
        return status in (SUCCESS, PASSED)
    if wanted == "failed":
        return status in ("failed", "interrupted")
    return status in (SUCCESS, PASSED, "failed", "interrupted")


def took(entry: dict) -> None:
    """The block ended: how long it took, nothing for one passed."""
    seconds = time.time() - entry.pop("since")
    if entry["status"] != PASSED:
        entry["seconds"] = round(seconds, 1)


async def run(job: Job, graph: "flows.Flow", state: dict[str, dict],
              begin: Callable[[str], Awaitable[dict]]) -> None:
    """state: {block: its line in the job's result}, each with a status,
    "waiting" at first. begin(block) does the block: what it gives goes into
    its state (status: success when not told; said: more words for the log),
    with the seconds it took (since: when it started, while it runs);
    JobFailed or OSError: it failed. Stopping the job cancels what runs:
    begin stops what it started. JobFailed at the end when a block failed."""
    running: dict[asyncio.Future, str] = {}
    try:
        while True:
            again = True
            while again:
                again = False
                for block in flows.order(graph):
                    entry = state[block]
                    if entry["status"] != "waiting":
                        continue
                    before = graph.before(block)
                    if any(state[a]["status"] in ("waiting", "running") for a in before):
                        continue
                    unmet = [a for a in before if not line_holds(state[a]["status"], graph.condition(a, block))]
                    if unmet:
                        entry["status"] = "skipped"
                        job.log(f"--- {block}: skipped (" + ", ".join(
                            f"{a} {state[a]['status']}, the line waits for {graph.condition(a, block)}"
                            for a in unmet) + ")")
                        again = True
                        continue
                    entry.update(status="running", since=time.time())
                    running[asyncio.ensure_future(begin(block))] = block
            if not running:
                break
            done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for future in done:
                block = running.pop(future)
                entry = state[block]
                try:
                    given = {"status": SUCCESS, **(future.result() or {})}
                except (JobFailed, OSError) as exc:
                    given = {"status": "failed", "error": str(exc)}
                said = given.pop("said", "")
                entry.update(given)
                took(entry)
                job.log(f"--- {block}: {entry['status']}" + (f", {said}" if said else "")
                        + (f": {entry['error']}" if entry.get("error") else ""))
    except BaseException:
        for future in running:
            future.cancel()
        # each stops what it started before the run itself ends
        await asyncio.gather(*running, return_exceptions=True)
        for block in running.values():
            state[block]["status"] = "stopped"
            took(state[block])
        raise
    # a block skipped because its line's condition was not met (one waiting
    # for a failure that did not come) is no failure of the run
    bad = [b for b, entry in state.items() if entry["status"] in ("failed", "stopped", "interrupted")]
    if bad:
        raise JobFailed("blocks that did not succeed: " + ", ".join(f"{b} ({state[b]['status']})" for b in bad))


async def child(job: Job, jobs, started: Job, why: str) -> Job:
    """started, a job of a block, waited for; stopped when the run is."""
    try:
        await jobs.wait(started)
    except asyncio.CancelledError:
        jobs.stop(started.id, why)
        raise
    return started
