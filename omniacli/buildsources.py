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
  <builds_dir>/vm/<build>/sources/<repository>, only the files, no git
  history, made again from nothing at every build.
- **Submodules**: git archive leaves them out, so each submodule of the
  exported commit (git ls-tree: its path and commit; its url from that
  commit's .gitmodules) is exported the same way from a clone of its own,
  at the commit the repository points to (what git submodule update
  takes), and so on inside it. A relative url is taken from the
  repository's; an ssh one (git@host:path, ssh://) is reached over https,
  with the builds' credential of that host. A commit missing from its
  remote (a submodule never pushed) fails the build, saying which.

The commit of each repository goes to the job's log and result.

**In the build machine** (a Windows guest) <builds_dir>/vm is a shared
folder on one drive letter (builds_letter, W by default), attached when
OmniaCLI starts the machine: a step finds {sources} at W:\\<build>\\sources,
{work} and {output} next to it, {tools} at W:\\tools. The machine keeps
only the recipe's virtualenv, on its own disk (VENVS\\<build>): {python}.
"""

from __future__ import annotations

import asyncio
import fnmatch
import posixpath
import re
import shutil
import tarfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .jobs import Job, JobFailed
from .ops import capture, child_env, run

FETCH_TIMEOUT = 1800
# submodules inside submodules: so deep at most
MAX_DEPTH = 8
# a url as it can be reached (the recipe's repositories are checked the same)
HTTPS_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::\d{1,5})?/[A-Za-z0-9._~/-]+")
SCP_URL = re.compile(r"(?:[A-Za-z0-9._-]+@)?([A-Za-z0-9.-]+):(?!/)(.+)")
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


# the shared folder of the build machines: builds_dir/vm, as a VM names it
VBOX_SHARE = "builds"
# where a Windows build machine keeps the recipes' virtualenvs
VENVS = "C:\\omniacli\\venvs"
FOLDERS = ("sources", "work", "output")


def share_dir(builds_dir: Path) -> Path:
    """What the build machines see on their letter."""
    return builds_dir / "vm"


def work_dir(builds_dir: Path, build: str) -> Path:
    """The folders of one build: sources, work and output."""
    return share_dir(builds_dir) / build


def tools_dir(builds_dir: Path) -> Path:
    return share_dir(builds_dir) / "tools"


def venv_dir(build: str) -> str:
    return f"{VENVS}\\{build}"


def places(build: str, letter: str) -> dict[str, str]:
    """{sources}, {work}, {output}, {tools} and {python} in a Windows build machine."""
    root = f"{letter}:\\{build}"
    return {"sources": f"{root}\\sources", "work": f"{root}\\work", "output": f"{root}\\output",
            "tools": f"{letter}:\\tools", "venv": venv_dir(build),
            "python": f"{venv_dir(build)}\\Scripts\\python.exe"}


def in_machine(path: str) -> str:
    """A path of the sources (with /) as the machine writes it."""
    return path.replace("/", "\\")


def clean_folders(builds_dir: Path, build: str) -> Path:
    """work and output emptied for a new build (sources: prepare); the
    build's folder."""
    folder = work_dir(builds_dir, build)
    for name in ("work", "output"):
        shutil.rmtree(folder / name, ignore_errors=True)
        (folder / name).mkdir(parents=True)
    tools_dir(builds_dir).mkdir(parents=True, exist_ok=True)
    return folder


def results(builds_dir: Path, build: str, pattern: str) -> list[Path]:
    """The files of the build's output whose name matches pattern."""
    output = work_dir(builds_dir, build) / "output"
    if not output.is_dir():
        return []
    return sorted(p for p in output.iterdir() if p.is_file() and fnmatch.fnmatchcase(p.name, pattern))


def publish(found: list[Path], folder: Path) -> list[Path]:
    """The results copied into folder (made when missing), each written
    beside first and then renamed, so a reader never sees half of one."""
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for path in found:
        target = folder / path.name
        partial = folder / f".{path.name}.partial"
        shutil.copyfile(path, partial)
        partial.replace(target)
        out.append(target)
    return out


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


def submodule_url(parent: str, url: str) -> str:
    """The https url a submodule is fetched from: relative to its
    repository's, or an ssh one over https; JobFailed when it cannot be."""
    url = url.strip()
    if url.startswith(("./", "../")):
        parts = urlsplit(parent)
        path = posixpath.normpath(posixpath.join(parts.path.rstrip("/"), url))
        url = urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    elif url.startswith("ssh://"):
        parts = urlsplit(url)
        url = urlunsplit(("https", parts.hostname or "", parts.path, "", ""))
    elif url.startswith("https://"):
        parts = urlsplit(url)
        host = parts.hostname or ""
        url = urlunsplit(("https", f"{host}:{parts.port}" if parts.port else host, parts.path, "", ""))
    elif (match := SCP_URL.fullmatch(url)) is not None:
        url = f"https://{match.group(1)}/{match.group(2).lstrip('/')}"
    if not HTTPS_URL.fullmatch(url) or ".." in url:
        raise JobFailed(f"the submodule url {url!r} cannot be reached over https")
    return url


async def submodules(path: Path, commit: str) -> list[tuple[str, str, str]]:
    """(path, commit, url as .gitmodules says) of each submodule of commit."""
    code, out = await capture(["git", "-C", str(path), "ls-tree", "-r", "-z", commit])
    if code:
        raise JobFailed(f"cannot list the files of {commit}: {out}")
    links = {}
    for entry in out.split("\0"):
        meta, _, name = entry.partition("\t")
        fields = meta.split()
        if len(fields) == 3 and fields[1] == "commit":
            links[name] = fields[2]
    if not links:
        return []
    code, out = await capture(["git", "-C", str(path), "config", "--blob", f"{commit}:.gitmodules", "-z",
                               "--get-regexp", r"^submodule\..*\.(path|url)$"])
    names: dict[str, dict[str, str]] = {}
    for entry in (out.split("\0") if code == 0 else []):
        key, _, value = entry.partition("\n")
        if not key:
            continue
        name, _, what = key.removeprefix("submodule.").rpartition(".")
        names.setdefault(name, {})[what] = value
    urls = {v["path"]: v.get("url", "") for v in names.values() if "path" in v}
    found = []
    for name, sub_commit in sorted(links.items()):
        if not urls.get(name):
            raise JobFailed(f"the submodule {name} has no url in the .gitmodules of {commit}")
        found.append((name, sub_commit, urls[name]))
    return found


async def export_tree(job: Job, builds_dir: Path, url: str, path: Path, commit: str, dest: Path,
                      options: tuple[str, ...], where: str, depth: int = 0) -> dict[str, dict[str, str]]:
    """commit's files in dest, with its submodules inside: {path of the
    submodule: {url, commit}}, theirs included."""
    await export(job, path, commit, dest)
    found: dict[str, dict[str, str]] = {}
    subs = await submodules(path, commit)
    if subs and depth >= MAX_DEPTH:
        raise JobFailed(f"{where}: submodules deeper than {MAX_DEPTH}")
    for sub_path, sub_commit, sub_url in subs:
        label = f"{where}/{sub_path}"
        https = submodule_url(url, sub_url)
        job.log(f"--- {label}: submodule {https} at {sub_commit}")
        mirror = await update_mirror(job, builds_dir, https, options)
        code, _ = await capture(["git", "-C", str(mirror), "cat-file", "-e", f"{sub_commit}^{{commit}}"])
        if code:
            raise JobFailed(f"{label}: the commit {sub_commit} is not in {https} (a submodule commit never pushed?)")
        found[sub_path] = {"url": https, "commit": sub_commit}
        inner = await export_tree(job, builds_dir, https, mirror, sub_commit, dest / sub_path, options, label,
                                  depth + 1)
        found.update({f"{sub_path}/{p}": v for p, v in inner.items()})
    return found


async def prepare(job: Job, recipe, build: str, builds_dir: Path, options: tuple[str, ...],
                  test: bool) -> dict[str, dict[str, str]]:
    """Every repository of the recipe fetched and exported into the build's
    sources, its submodules inside: {repository: {branch, commit,
    submodules: {path: {url, commit}}}}."""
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
        subs = await export_tree(job, builds_dir, repo.url, path, commit, sources / repo.name, options, repo.name)
        found[repo.name] = {"branch": branch, "commit": commit, **({"submodules": subs} if subs else {})}
    # what an earlier version of the recipe had, and this one has not
    if sources.is_dir():
        for stale in sources.iterdir():
            if stale.name not in found:
                shutil.rmtree(stale, ignore_errors=True) if stale.is_dir() else stale.unlink()
    return found
