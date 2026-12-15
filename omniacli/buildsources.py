# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The sources of a build made by a recipe (builds.py): OmniaCLI keeps a
clone of each repository and exports from it what the build compiles.

- **One clone per repository** (git clone --mirror: no working copy), in
  <builds_dir>/git/<host>/<path>.git, shared by every recipe that names
  it. Before a build it is fetched, with the builds' git credentials
  (gitcredentials.BUILDS_SCOPE).
- **The commit**: a production build takes the repository's branch; a
  test build the newest commit (committer date) of the branch and its
  development branches, as the build rule says ("a test build takes, in
  every repository, the branch holding its latest commits").
- **The export**: git archive of that commit into
  <builds_dir>/work/<build>/sources/<repository>, only the files, no git
  history, made again from nothing at every build. git archive does not
  take submodules.

The commit of each repository goes to the job's log and result.
"""

from __future__ import annotations

import asyncio
import shutil
import tarfile
from pathlib import Path
from urllib.parse import urlsplit

from .jobs import Job, JobFailed
from .ops import capture, child_env, run

FETCH_TIMEOUT = 1800
# git never asks for a password on a terminal: without a credential that
# works, it fails at once
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0"}

_locks: dict[Path, asyncio.Lock] = {}


def mirror_path(builds_dir: Path, url: str) -> Path:
    """Where the clone of url is kept: git/<host>/<path>.git."""
    parts = urlsplit(url)
    host = parts.netloc.lower().replace(":", "_")
    path = parts.path.strip("/").removesuffix(".git")
    return builds_dir / "git" / host / f"{path}.git"


def work_dir(builds_dir: Path, build: str) -> Path:
    """The folders of one build: sources, and in the next steps work and output."""
    return builds_dir / "work" / build


async def update_mirror(job: Job, builds_dir: Path, url: str, options: tuple[str, ...]) -> Path:
    """The clone of url, made the first time, fetched after; one git at a
    time on it."""
    path = mirror_path(builds_dir, url)
    lock = _locks.setdefault(path, asyncio.Lock())
    async with lock:
        env = child_env(GIT_ENV)
        if (path / "HEAD").is_file():
            await run(job, ["git", *options, "-C", str(path), "fetch", "--prune", "origin"],
                      timeout=FETCH_TIMEOUT, env=env)
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        shutil.rmtree(partial, ignore_errors=True)
        await run(job, ["git", *options, "clone", "--mirror", url, str(partial)], timeout=FETCH_TIMEOUT, env=env)
        partial.rename(path)
        return path


async def newest(path: Path, branches: list[str]) -> tuple[str, str] | None:
    """(branch, commit) of the newest commit among branches (the first
    named wins a tie); None: none of them is in the repository."""
    best = None
    for branch in branches:
        code, out = await capture(["git", "-C", str(path), "log", "-1", "--format=%ct %H",
                                   f"refs/heads/{branch}", "--"])
        if code or not out:
            continue
        when, commit = out.split()
        if best is None or int(when) > best[0]:
            best = (int(when), branch, commit)
    return None if best is None else (best[1], best[2])


async def export(job: Job, path: Path, commit: str, dest: Path) -> None:
    """The files of commit in dest, made again from nothing."""
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    archive = dest.with_name(dest.name + ".tar")
    try:
        await run(job, ["git", "-C", str(path), "archive", "--format=tar", "-o", str(archive), commit])
        with tarfile.open(archive) as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(dest, filter="data")
            else:  # Python without extraction filters: an archive git made of our own clone
                tar.extractall(dest)
    finally:
        archive.unlink(missing_ok=True)


async def prepare(job: Job, recipe, build: str, builds_dir: Path, options: tuple[str, ...],
                  test: bool) -> dict[str, dict[str, str]]:
    """Every repository of the recipe fetched and exported into the build's
    sources: {repository: {branch, commit}}."""
    sources = work_dir(builds_dir, build) / "sources"
    found: dict[str, dict[str, str]] = {}
    for repo in recipe.repositories:
        job.log(f"--- {repo.name}: {repo.url}")
        path = await update_mirror(job, builds_dir, repo.url, options)
        branches = [repo.branch, *repo.dev_branches] if test else [repo.branch]
        chosen = await newest(path, branches)
        if chosen is None or (not test and chosen[0] != repo.branch):
            raise JobFailed(f"{repo.name}: no branch {repo.branch} in {repo.url}")
        missing = [b for b in branches if b != chosen[0] and await newest(path, [b]) is None]
        if missing:
            job.log(f"{repo.name}: no branch {', '.join(missing)} (skipped)")
        branch, commit = chosen
        job.log(f"{repo.name}: {branch} {commit}" + (" (the newest of " + ", ".join(branches) + ")" if test else ""))
        await export(job, path, commit, sources / repo.name)
        found[repo.name] = {"branch": branch, "commit": commit}
    # what an earlier version of the recipe had, and this one has not
    if sources.is_dir():
        for stale in sources.iterdir():
            if stale.name not in found:
                shutil.rmtree(stale, ignore_errors=True) if stale.is_dir() else stale.unlink()
    return found
