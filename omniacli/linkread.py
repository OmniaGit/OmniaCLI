# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the MCP tools read of a linked instance, through the JSON its pages
read (GET only, with the link's token): an OmniaCLI there of before these
tools answers them too."""

from __future__ import annotations

from urllib.parse import quote

import httpx

from .config import LinkTarget
from .linkcopy import refused
from .links import LinkClients, describe_error, link_headers

# bytes of a log read back from its end: a first guess for each line asked,
# and the most of one call (logtail.MAX_READ gives them in steps)
LINE_BYTES = 200
MAX_BACK = 8 * 1024 * 1024
# the most jobs GET /api/jobs gives
MAX_JOBS = 200
_JOB_FIELDS = ("id", "title", "servers", "instances", "status", "source", "created", "started",
               "finished", "error", "result")


class LinkReadError(Exception):
    """Why a linked instance could not be read."""


def _segment(name: str) -> str:
    """A name as one segment of a path there, never another path."""
    if name in ("", ".", ".."):
        raise LinkReadError(f"{name!r} is not a name")
    return quote(name, safe="")


class LinkReader:
    """Reads a link as `user` with at most `role`: the other instance applies
    the lower of it and of the link's own role."""

    def __init__(self, clients: LinkClients, link: LinkTarget, user: str, role: str):
        self.clients, self.link = clients, link
        self.headers = link_headers(link, user, role)

    async def _get(self, path: str, what: str, **params):
        try:
            # first: a changed link (a new tunnel port) is no longer down
            client = self.clients.client(self.link)
            if why := self.clients.unreachable(self.link):
                raise LinkReadError(f"link {self.link.name}: {why}")
            resp = await client.get(path, headers=self.headers, params=params or None)
        except httpx.HTTPError as exc:
            self.clients.answered(self.link, exc)
            raise LinkReadError(f"link {self.link.name}: {describe_error(exc)}") from exc
        except OSError as exc:
            # its CA file
            raise LinkReadError(f"link {self.link.name}: {exc}") from exc
        self.clients.answered(self.link)
        if resp.status_code != 200:
            raise LinkReadError(str(refused(self.link, resp, what, "user")))
        try:
            return resp.json()
        except ValueError as exc:
            raise LinkReadError(f"link {self.link.name} did not answer {what} with JSON: "
                                "is it an OmniaCLI?") from exc

    async def info(self) -> dict:
        """Its version, and the role this reader gets there."""
        data = await self._get("/api/info", "its version")
        return {"version": data.get("version"), "role": data.get("role")}

    async def servers(self) -> list[dict]:
        return await self._get("/api/servers", "its servers")

    async def log(self, server: str, role: str, wanted: int) -> list[str]:
        """The last `wanted` lines of an instance's log, fewer when they are
        more than MAX_BACK bytes, or of a compose instance (the last 300)."""
        path = f"/api/servers/{_segment(server)}/{_segment(role)}/log"
        what = f"the log of {server}/{role}"
        last = await self._get(path, what)
        lines, end, inode = last["lines"], last["pos"], last["inode"]
        back = wanted * LINE_BYTES
        # inode 0: docker compose logs, whose pos is a time, not a place
        while inode and len(lines) < wanted:
            start = max(end - min(back, MAX_BACK), 0)
            read, pos = [], start
            while pos < end:
                part = await self._get(path, what, pos=pos, inode=inode)
                if part["rotated"]:
                    return lines[-wanted:]  # a new file meanwhile: what was read of the old one
                read += part["lines"]
                pos = part["pos"]
                if not part["more"]:
                    break
            # a read from the middle starts inside a line
            lines = read[1:] if start else read
            if start == 0 or back >= MAX_BACK:
                break
            back *= 4
        return lines[-wanted:]

    async def jobs(self) -> list[dict]:
        """Its last jobs, newest first, without their logs."""
        data = await self._get("/api/jobs", "its jobs", limit=MAX_JOBS)
        return [{k: job.get(k) for k in _JOB_FIELDS if k in job} for job in data["jobs"]]

    async def job(self, job_id: str, tail: int) -> dict:
        data = await self._get(f"/api/jobs/{_segment(job_id)}", f"the job {job_id}")
        return {**{k: data.get(k) for k in _JOB_FIELDS}, "log": data["lines"][-tail:]}


def filter_job_rows(rows: list[dict], server: str = "", query: str = "") -> list[dict]:
    """As jobs.filter_jobs, of the jobs a linked instance gave."""
    if server:
        rows = [j for j in rows if server in (j.get("servers") or [])]
    words = query.lower().split()

    def text(job: dict) -> str:
        return " ".join([job.get("title") or "", job.get("source") or "", job.get("error") or "",
                         *(job.get("instances") or [])]).lower()
    return [j for j in rows if all(w in text(j) for w in words)]
