# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The sources of a build made by a recipe (builds.py): OmniaCLI keeps a
clone of each repository and exports from it what the build compiles.

- **One clone per repository** (git clone --mirror: no working copy), in
  <builds_dir>/git/<host>/<path>.git, shared by every recipe that names
  it. Before a build it is fetched, with the builds' git credentials
  (gitcredentials.BUILDS_SCOPE).
- **The commit**, by the stage (KINDS), each with its own branch (the
  build rule of 2026-12-18): a develop
  build takes the newest of the development branches (2026_dev_matteo;
  with none, the candidate branch, then the branch), merging nothing; a
  test build first merges the development branches into the candidate
  branch (2026_candidate, made from the branch the first time) and pushes
  it; a production build first merges the candidate branch into the
  branch (2026) and pushes it. Each builds what it pushed.
- **The merge** is made in a worktree of OmniaCLI's own clone (never in a
  developer's checkout), one branch after the other: one
  already in the branch changes nothing, a conflict fails the build
  before anything is pushed, naming the files; a merge commit carries
  MERGER as its author. The push is a plain one: a branch that moved
  there in the meantime refuses it, and the build fails.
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
only the recipe's virtualenv, on its own disk (<builds_local>\\venvs\\<build>): {python}.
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

from . import builds
from .jobs import Job, JobFailed
from .ops import capture, child_env, run

FETCH_TIMEOUT = 1800
# develop: local, nothing merged; test and production: merged and pushed
KINDS = builds.KINDS
# the tag a successful build puts on what it built, in every repository of
# its recipe: <stage>_<product>_<version> (the build rule of 2026-12-18);
# the product in it because the same repository is in several recipes,
# each numbering its own builds
TAG_PREFIX = {"develop": "dev", "test": "test", "production": "prod"}
TAG = re.compile(r"(dev|test|prod)_[A-Za-z0-9][A-Za-z0-9._-]{0,63}_\d{4}\.1\.\d{1,5}")
# the author of the merge commits OmniaCLI makes
MERGER = ("OmniaCLI", "omniacli@localhost")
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
LOCAL = "C:\\omniacli"  # OmniaCLI's folder on a build machine's own disk (builds_local)
CMD = "C:\\Windows\\System32\\cmd.exe"
FOLDERS = ("sources", "work", "output")


def share_dir(builds_dir: Path) -> Path:
    """What the build machines see on their letter."""
    return builds_dir / "vm"


def work_dir(builds_dir: Path, build: str) -> Path:
    """The folders of one build: sources, work and output."""
    return share_dir(builds_dir) / build


def tools_dir(builds_dir: Path) -> Path:
    return share_dir(builds_dir) / "tools"


def venv_dir(build: str, local: str = LOCAL) -> str:
    return f"{local}\\venvs\\{build}"


def places(build: str, letter: str, local: str = LOCAL) -> dict[str, str]:
    """{sources}, {work}, {output}, {tools}, {inputs}, {local} (a folder of
    the build's own on the machine's disk), {python} and {cmd} in a Windows
    build machine."""
    root = f"{letter}:\\{build}"
    return {"sources": f"{root}\\sources", "work": f"{root}\\work", "output": f"{root}\\output",
            "inputs": f"{root}\\inputs",
            "tools": f"{letter}:\\tools", "venv": venv_dir(build, local),
            "python": f"{venv_dir(build, local)}\\Scripts\\python.exe",
            "local": f"{local}\\work\\{build}", "cmd": CMD, "sep": "\\"}


def linux_places(build: str) -> dict[str, str]:
    """The same places in a Linux build machine (containertype.py): the
    builds' folder on /builds, its own folder on /local, bash for {cmd}."""
    root = f"/builds/{build}"
    return {"sources": f"{root}/sources", "work": f"{root}/work", "output": f"{root}/output",
            "inputs": f"{root}/inputs", "tools": "/builds/tools", "venv": f"/local/venvs/{build}",
            "python": f"/local/venvs/{build}/bin/python", "local": f"/local/work/{build}",
            "cmd": "/bin/bash", "sep": "/"}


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


def publish(found: list[Path], folder: Path, names: list[str] | None = None) -> list[Path]:
    """The results copied into folder (made when missing), each under its
    name of names (default: its own), written beside first and then
    renamed, so a reader never sees half of one. JobFailed: two results
    would take the same name."""
    names = names or [p.name for p in found]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise JobFailed(f"two results would be published as {', '.join(twice)}: the recipe's names "
                        "need {version} or {ext} to tell them apart, or results one file")
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for path, name in zip(found, names):
        target = folder / name
        partial = folder / f".{name}.partial"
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


async def tip(path: Path, branch: str) -> str | None:
    """The commit of branch in the clone at path; None: no such branch."""
    code, out = await capture(["git", "-C", str(path), "rev-parse", "--verify", "-q",
                               f"refs/heads/{branch}^{{commit}}"])
    return out.strip() if code == 0 and out.strip() else None


async def merge_into(job: Job, builds_dir: Path, build: str, repo, path: Path, options: tuple[str, ...],
                     into: str, sources: list[str], start: str | None = None,
                     author: tuple[str, str] = MERGER, push: bool = True) -> tuple[str, list[str]]:
    """sources (branches of repo) merged into its branch into and pushed:
    into's commit after it, and the branches that brought something. An
    into the repository has not yet is made from the branch start (and
    pushed, even with nothing merged). author: (name, email) of the merge
    commits. push False: merged here only (a flow's repository block; its
    push operation sends it), the commit kept in the clone by its hash.
    JobFailed on a conflict (nothing pushed) or a push refused."""
    before = await tip(path, into)
    base = before
    if before is None:
        base = await tip(path, start) if start else None
        if base is None:
            raise JobFailed(f"{repo.name}: no branch {into} in {repo.url}")
        job.log(f"{repo.name}: no branch {into} yet: made from {start}")
    present = [b for b in sources if await tip(path, b) is not None]
    gone = [b for b in sources if b not in present]
    if gone:
        job.log(f"{repo.name}: no branch {', '.join(gone)} (skipped)")
    if not present and before is not None:
        return before, []
    tree = builds_dir / "merge" / build / repo.name
    shutil.rmtree(tree, ignore_errors=True)
    tree.parent.mkdir(parents=True, exist_ok=True)
    await run(job, ["git", "-C", str(path), "worktree", "prune"])
    await run(job, ["git", "-C", str(path), "worktree", "add", "-q", "--detach", str(tree), base])
    # the environment, not -c user.*: a GIT_AUTHOR_* OmniaCLI runs with wins over -c
    who = child_env({**GIT_ENV, "GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1],
                     "GIT_COMMITTER_NAME": author[0], "GIT_COMMITTER_EMAIL": author[1]})
    merged = []
    try:
        for dev in present:
            code, _ = await capture(["git", "-C", str(tree), "merge-base", "--is-ancestor",
                                     f"refs/heads/{dev}", "HEAD"])
            if code == 0:
                job.log(f"{repo.name}: {dev} is already in {into}")
                continue
            code, out = await capture(["git", "-C", str(tree), "merge", "--no-edit",
                                       "-m", f"Merge {dev} into {into}", f"refs/heads/{dev}"], env=who)
            if code:
                _, files = await capture(["git", "-C", str(tree), "diff", "--name-only", "--diff-filter=U"])
                conflicts = ", ".join(files.split()) or out.strip()[-500:]
                raise JobFailed(f"{repo.name}: merging {dev} into {into} conflicts ({conflicts}): "
                                f"nothing was pushed; merge it by hand, push {into}, then run it again")
            job.log(f"{repo.name}: {dev} merged into {into}")
            merged.append(dev)
        _, after = await capture(["git", "-C", str(tree), "rev-parse", "HEAD"])
        after = after.strip()
        if after != before and not push:
            job.log(f"{repo.name}: merged here, {into} not pushed")
        elif after != before:
            job.log(f"{repo.name}: {into} pushed")
            await run(job, ["git", *options, "-C", str(tree), "push", repo.url,
                            f"{after}:refs/heads/{into}"], timeout=FETCH_TIMEOUT, env=child_env(GIT_ENV))
            # a branch made here has no old value to check
            await run(job, ["git", "-C", str(path), "update-ref", f"refs/heads/{into}", after,
                            *([before] if before else [])])
        return after, merged
    finally:
        shutil.rmtree(tree, ignore_errors=True)
        await capture(["git", "-C", str(path), "worktree", "prune"])


def tag_name(kind: str, product: str, version: str) -> str:
    """The tag of a build: dev_ApiCadTrayManager_2026.1.6."""
    name = f"{TAG_PREFIX[kind]}_{product}_{version}"
    if not TAG.fullmatch(name):
        raise JobFailed(f"{name!r} is not a tag of a build (<stage>_<product>_<year>.1.<n>)")
    return name


def tag_of(kind: str, version: str, name: str) -> bool:
    """Whether name is the tag of a build of that kind and version (a link
    sends the tag its build puts)."""
    return bool(TAG.fullmatch(name)) and name.startswith(f"{TAG_PREFIX.get(kind, '?')}_") \
        and name.endswith(f"_{version}")


async def tag_sources(job: Job, builds_dir: Path, recipe, found: dict, name: str,
                      options: tuple[str, ...]) -> dict[str, str]:
    """The commit each repository of the recipe built (found, as prepare
    gave it) tagged name in OmniaCLI's clone, then each tag pushed: a
    lightweight tag, the same commit already tagged so changing nothing.
    {repository: commit}. JobFailed when the tag is on another commit
    (here or there) or the push is refused."""
    tagged: dict[str, str] = {}
    for repo in recipe.repositories:
        commit = (found.get(repo.name) or {}).get("commit")
        if not commit:
            raise JobFailed(f"{repo.name}: no commit built to tag")
        path = mirror_path(builds_dir, repo.url)
        code, out = await capture(["git", "-C", str(path), "rev-parse", "--verify", "-q",
                                   f"refs/tags/{name}^{{commit}}"])
        if code == 0 and out.strip():
            if out.strip() != commit:
                raise JobFailed(f"{repo.name}: the tag {name} is already on {out.strip()}, not on {commit}")
        else:
            await run(job, ["git", "-C", str(path), "tag", name, commit])
        tagged[repo.name] = commit
    for repo in recipe.repositories:
        await run(job, ["git", *options, "-C", str(mirror_path(builds_dir, repo.url)), "push", repo.url,
                        f"refs/tags/{name}:refs/tags/{name}"], timeout=FETCH_TIMEOUT, env=child_env(GIT_ENV))
        job.log(f"{repo.name}: {tagged[repo.name]} tagged {name}")
    return tagged


async def develop_commit(job: Job, repo, path: Path) -> tuple[str, str]:
    """(branch, commit) a develop build takes: the newest of the
    development branches; with none of them in the repository, its
    candidate branch, then its branch. Nothing merged or pushed."""
    present = await newest(path, repo.dev_branches) if repo.dev_branches else None
    gone = [b for b in repo.dev_branches if (present is None or b != present[0]) and await tip(path, b) is None]
    if gone:
        job.log(f"{repo.name}: no branch {', '.join(gone)} (skipped)")
    if present is not None:
        if len(repo.dev_branches) > 1:
            job.log(f"{repo.name}: {present[0]} {present[1]} (the newest of {', '.join(repo.dev_branches)})")
        else:
            job.log(f"{repo.name}: {present[0]} {present[1]}")
        return present
    for branch in (repo.candidate, repo.branch):
        commit = await tip(path, branch)
        if commit is not None:
            why = "no development branch" if repo.dev_branches else "it names no development branch"
            job.log(f"{repo.name}: {branch} {commit} ({why})")
            return branch, commit
    raise JobFailed(f"{repo.name}: no branch {repo.branch} in {repo.url}")


async def stage_commit(job: Job, repo, path: Path, kind: str) -> tuple[str, str]:
    """(branch, commit) a test or an install recipe takes, nothing merged
    or pushed: develop the newest development branch, test the candidate
    branch (the branch while there is none), production the branch."""
    if kind == "develop":
        return await develop_commit(job, repo, path)
    for branch in ((repo.candidate, repo.branch) if kind == "test" else (repo.branch,)):
        commit = await tip(path, branch)
        if commit is not None:
            job.log(f"{repo.name}: {branch} {commit}")
            return branch, commit
    raise JobFailed(f"{repo.name}: no branch {repo.candidate if kind == 'test' else repo.branch} in {repo.url}")


def repository_key(url: str) -> str:
    """One key for the addresses of the same repository (case, a final /
    or .git aside)."""
    url = url.strip().rstrip("/").lower()
    return url[:-4] if url.endswith(".git") else url


async def flow_sources(job: Job, recipes: list, run: str, builds_dir: Path, options: tuple[str, ...],
                       kind: str, skip: set[str] = frozenset()) -> dict[str, dict]:
    """The commit of every repository the recipes of a flow name, taken
    once for the whole run (flows.py), by repository_key: {commit, branch,
    from}. develop: the newest development branch; test and production:
    merged and pushed as a build recipe does (prepare), when a build recipe
    of the flow has the repository, else its stage's branch as it is. Two
    recipes naming one repository with other branches fail it."""
    if kind not in KINDS:
        raise JobFailed(f"no kind of build {kind!r}: {', '.join(KINDS)}")
    groups: dict[str, list] = {}
    for recipe in recipes:
        for repo in recipe.repositories:
            # skip: the ones a repository block of the flow gives
            if repository_key(repo.url) not in skip:
                groups.setdefault(repository_key(repo.url), []).append((recipe, repo))
    found: dict[str, dict] = {}
    for key, named in groups.items():
        repo = named[0][1]
        branches = {(r.branch, r.candidate, tuple(r.dev_branches)) for _, r in named}
        if len(branches) > 1:
            raise JobFailed(f"{repo.url}: the recipes of the flow name it with other branches "
                            "(branch, candidate_branch, dev_branches must be the same)")
        job.log(f"--- {repo.url}")
        path = await update_mirror(job, builds_dir, repo.url, options)
        if kind == "develop":
            branch, commit = await develop_commit(job, repo, path)
        elif any(getattr(r, "type", "build") == "build" for r, _ in named):
            into, merging, start = (repo.candidate, repo.dev_branches, repo.branch) if kind == "test" \
                else (repo.branch, [repo.candidate], None)
            async with _locks.setdefault(path, asyncio.Lock()):
                commit, _ = await merge_into(job, builds_dir, run, repo, path, options, into, merging, start)
            branch = into
            job.log(f"{repo.name}: {branch} {commit}")
        else:
            branch, commit = await stage_commit(job, repo, path, kind)
        found[key] = {"commit": commit, "branch": branch, "from": "the flow's sources"}
    return found


# --- one operation on a clone (path), its lock held by the caller: a flow's
# repository block and the Repository object (objects/repository) use the same

def clone_lock(path: Path) -> asyncio.Lock:
    """One git at a time on the clone at path."""
    return _locks.setdefault(path, asyncio.Lock())


async def take_commit(repo, path: Path, branch: str) -> str:
    """The commit of a branch that must be there."""
    commit = await tip(path, branch)
    if commit is None:
        raise JobFailed(f"{repo.name}: no branch {branch} in {repo.url}")
    return commit


async def push_commit(job: Job, repo, path: Path, options: tuple[str, ...], commit: str, branch: str) -> None:
    """commit sent to branch: a plain push, git refuses one that is not a
    fast-forward."""
    await run_git_push(job, options, path, repo.url, f"{commit}:refs/heads/{branch}")
    await run(job, ["git", "-C", str(path), "update-ref", f"refs/heads/{branch}", commit])


async def make_branch(job: Job, repo, path: Path, options: tuple[str, ...], name: str, source: str) -> str:
    """The new branch name at source's commit, pushed; its commit. One
    already there on that commit is left, on another it is refused."""
    start = await take_commit(repo, path, source)
    there = await tip(path, name)
    if there is not None and there != start:
        raise JobFailed(f"{repo.name}: the branch {name} is already there, on {there}: it is not moved")
    if there is None:
        await push_commit(job, repo, path, options, start, name)
    return start


async def tag_commit(path: Path, name: str) -> str | None:
    """The commit a tag is on; None: no such tag."""
    code, out = await capture(["git", "-C", str(path), "rev-parse", "--verify", "-q", f"refs/tags/{name}^{{commit}}"])
    return out.strip() if code == 0 and out.strip() else None


async def make_tag(job: Job, repo, path: Path, options: tuple[str, ...], name: str, commit: str,
                   author: tuple[str, str]) -> None:
    """commit tagged name (annotated: it carries its author), pushed."""
    there = await tag_commit(path, name)
    if there is not None and there != commit:
        raise JobFailed(f"{repo.name}: the tag {name} is already on {there}, not on {commit}")
    if there is None:
        await run(job, ["git", "-C", str(path), "tag", "-a", "-m", name, name, commit],
                  env=child_env({**GIT_ENV, "GIT_COMMITTER_NAME": author[0], "GIT_COMMITTER_EMAIL": author[1]}))
    await run_git_push(job, options, path, repo.url, f"refs/tags/{name}:refs/tags/{name}")


async def repository_block(job: Job, block, run_name: str, builds_dir: Path, options: tuple[str, ...],
                           author: tuple[str, str], start: dict | None = None) -> dict:
    """A flow's repository block (flows.RepositoryBlock): its operations
    in order, each on the commit the one before left (the first on start,
    the commit a repository block before it ended on); the merges made
    here only, as author (name, email), sent by a push. {commit, branch,
    from}: the commit it ends on, for the blocks after it."""
    from types import SimpleNamespace
    repo = SimpleNamespace(name=block.name, url=block.url)
    job.log(f"--- {block.url}")
    path = await update_mirror(job, builds_dir, block.url, options)
    branch, commit = (str((start or {}).get("branch") or ""), str((start or {}).get("commit") or ""))
    if commit:
        job.log(f"{repo.name}: from {branch} {commit}, as the block before left it")
    async with _locks.setdefault(path, asyncio.Lock()):
        for op in block.do:
            job.log(f"{repo.name}: {op}")
            if op.what == "take":
                branch, commit = op.names[0], await take_commit(repo, path, op.names[0])
            elif op.what == "merge":
                for source in op.names:
                    await take_commit(repo, path, source)
                commit, _ = await merge_into(job, builds_dir, run_name, repo, path, options, op.target, op.names,
                                             op.names[0], author, push=False)
                branch = op.target
            elif op.what == "push":
                if not commit:
                    raise JobFailed(f"{repo.name}: push {op.names[0]}: no commit to push (a take or a merge "
                                    "before it, in this block or a repository block before it)")
                await push_commit(job, repo, path, options, commit, op.names[0])
                branch = op.names[0]
            elif op.what == "branch":
                branch, commit = op.names[0], await make_branch(job, repo, path, options, op.names[0], op.target)
            else:
                if not commit:
                    raise JobFailed(f"{repo.name}: tag {op.names[0]}: no commit to tag (a take or a merge before it, "
                                    "in this block or a repository block before it)")
                await make_tag(job, repo, path, options, op.names[0], commit, author)
            job.log(f"{repo.name}: {branch} {commit}")
    return {"commit": commit, "branch": branch, "from": "the flow's repository block"}


async def run_git_push(job: Job, options: tuple[str, ...], path: Path, url: str, refspec: str) -> None:
    await run(job, ["git", *options, "-C", str(path), "push", url, refspec], timeout=FETCH_TIMEOUT,
              env=child_env(GIT_ENV))


def flow_pins(recipe, taken: dict[str, dict]) -> dict[str, dict]:
    """The commits a recipe's repositories take in a run of a flow."""
    return {r.name: taken[repository_key(r.url)] for r in recipe.repositories if repository_key(r.url) in taken}


async def pinned_commit(job: Job, repo, path: Path, given: dict) -> str:
    """The commit given (the one the build a test takes was made from),
    present in the clone at path."""
    commit = str(given.get("commit") or "")
    code, _ = await capture(["git", "-C", str(path), "cat-file", "-e", f"{commit}^{{commit}}"])
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or code:
        raise JobFailed(f"{repo.name}: no commit {commit} in {repo.url} (taken from {given.get('from')})")
    job.log(f"{repo.name}: {commit} (from {given.get('from')})")
    return commit


async def prepare(job: Job, recipe, build: str, builds_dir: Path, options: tuple[str, ...],
                  kind: str, pinned: dict[str, dict] | None = None) -> dict[str, dict[str, str]]:
    """Every repository of the recipe fetched (merged and pushed by the
    stage of a test or production build) and exported into the build's sources, its submodules inside:
    {repository: {branch, commit, merged, submodules: {path: {url,
    commit}}}}. A test or an install recipe merges and pushes nothing:
    a repository of pinned ({name: {commit, from}}) takes that commit, the
    others their stage's branch as it is (stage_commit)."""
    if kind not in KINDS:
        raise JobFailed(f"no kind of build {kind!r}: {', '.join(KINDS)}")
    sources = work_dir(builds_dir, build) / "sources"
    # there even with no repository (an install): the machine looks at it
    sources.mkdir(parents=True, exist_ok=True)
    found: dict[str, dict[str, str]] = {}
    for repo in recipe.repositories:
        job.log(f"--- {repo.name}: {repo.url}")
        path = await update_mirror(job, builds_dir, repo.url, options)
        merged: list[str] = []
        if repo.name in (pinned or {}):
            # a test's input build, or a flow, chose it: nothing merged here
            branch = str(pinned[repo.name].get("branch") or "")
            commit = await pinned_commit(job, repo, path, pinned[repo.name])
        elif getattr(recipe, "type", "build") != "build":
            branch, commit = await stage_commit(job, repo, path, kind)
        elif kind == "develop":
            branch, commit = await develop_commit(job, repo, path)
        else:
            # test: the development branches into candidate (made from
            # branch the first time); production: candidate into branch
            into, merging, start = (repo.candidate, repo.dev_branches, repo.branch) if kind == "test" \
                else (repo.branch, [repo.candidate], None)
            async with _locks.setdefault(path, asyncio.Lock()):
                commit, merged = await merge_into(job, builds_dir, build, repo, path, options, into, merging, start)
            branch = into
            job.log(f"{repo.name}: {branch} {commit}")
        subs = await export_tree(job, builds_dir, repo.url, path, commit, sources / repo.name, options, repo.name)
        found[repo.name] = {"branch": branch, "commit": commit, **({"merged": merged} if merged else {}),
                            **({"from": pinned[repo.name]["from"]} if repo.name in (pinned or {}) else {}),
                            **({"submodules": subs} if subs else {})}
    # what an earlier version of the recipe had, and this one has not
    if sources.is_dir():
        for stale in sources.iterdir():
            if stale.name not in found:
                shutil.rmtree(stale, ignore_errors=True) if stale.is_dir() else stale.unlink()
    return found
