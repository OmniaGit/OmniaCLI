# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Repository's actions on OmniaCLI's own clone (buildsources: the
operations a flow's repository block makes are the same functions)."""

from __future__ import annotations

import datetime
import json
import re
from pathlib import Path

from ... import buildsources, private
from ...ops import capture
from ..api import ActionRefused, Context, Field, Job, JobFailed, Simulation, View

COMMIT_ID = re.compile(r"[0-9a-f]{40}")
TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
SHOWN = 30  # commits listed by a comparison


def _git(ctx: Context):
    return ctx.services["git"]


def path_of(ctx: Context, repo) -> Path:
    return buildsources.mirror_path(_git(ctx).builds_dir, repo.url)


def is_there(path: Path) -> bool:
    return (path / "HEAD").is_file()


async def _fresh(ctx: Context, job: Job, repo) -> Path:
    return await buildsources.update_mirror(job, _git(ctx).builds_dir, repo.url, _git(ctx).options())


def _quiet() -> Job:
    """The job of a simulation: its log is thrown away."""
    return Job(id="simulation", title="", instances=[], source="")


async def _fresh_to_look(ctx: Context, repo, out: Simulation) -> Path | None:
    """The clone up to date for a simulation; None when it is not there yet:
    it is not made only to look (a big one takes long)."""
    path = path_of(ctx, repo)
    if not is_there(path):
        out.later("OmniaCLI has no clone of it yet: the action makes it first (a big repository takes a while). "
                  "Fetch it to see here what would happen")
        return None
    return await _fresh(ctx, _quiet(), repo)


async def _lines(path: Path, *args: str) -> list[str]:
    code, out = await capture(["git", "-C", str(path), *args])
    if code:
        raise JobFailed(f"git {args[0]} failed: {out}")
    return out.splitlines()


async def _missing(path: Path, base: str, other: str) -> list[str]:
    """The commits other has and base has not, newest first."""
    return await _lines(path, "log", "--format=%h %cs %an: %s", f"{base}..{other}")


async def _is_ancestor(path: Path, old: str, new: str) -> bool:
    code, _ = await capture(["git", "-C", str(path), "merge-base", "--is-ancestor", old, new])
    return code == 0


# --- the merges not pushed yet ----------------------------------------------

def _pending_file(ctx: Context, repo) -> Path:
    # by its address: a repository renamed keeps them
    return ctx.folder / (re.sub(r"[^a-z0-9]+", "-", repo.key).strip("-") + ".json")


def pending(ctx: Context, repo) -> dict[str, dict]:
    """{branch: {commit, from, by, when}}: merged here, not sent."""
    try:
        data = json.loads(_pending_file(ctx, repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_pending(ctx: Context, repo, found: dict) -> None:
    path = _pending_file(ctx, repo)
    path.parent.mkdir(parents=True, mode=private.FOLDER_MODE, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with private.new_file(tmp) as fh:
        fh.write(json.dumps(found, indent=1).encode("utf-8"))
    tmp.replace(path)


# --- what the page shows ------------------------------------------------------

async def known_branches(ctx: Context, repo) -> list[str]:
    """The branches of the lines, then the others of the clone."""
    path, found = path_of(ctx, repo), repo.branches()
    if is_there(path):
        found += [b for b in await _lines(path, "for-each-ref", "--format=%(refname:strip=2)", "refs/heads")
                  if b not in found]
    return found


async def describe(ctx: Context, repo, view: View) -> None:
    path = path_of(ctx, repo)
    there = is_there(path)
    if there:
        stamp = max((p.stat().st_mtime for p in (path / "FETCH_HEAD", path / "HEAD") if p.exists()), default=0)
        view.facts.append(("OmniaCLI's clone", f"{path}, fetched {datetime.datetime.fromtimestamp(stamp):%Y-%m-%d %H:%M}"))
    else:
        view.facts.append(("OmniaCLI's clone", "not made yet: the first action that needs it makes it"))
    rows = []
    for line in repo.lines:
        before = ""
        for stage, branch in line.branches():
            last = ahead = ""
            if there:
                commit = await buildsources.tip(path, branch)
                if commit is None:
                    last = "not there"
                else:
                    last = (await _lines(path, "log", "-1", "--format=%h %cs %s", commit))[0]
                    if before:
                        count = len(await _missing(path, f"refs/heads/{before}", commit))
                        ahead = f"{count} over {before}" if count else f"nothing over {before}"
                    before = branch if stage != "develop" else before
            rows.append([line.name, stage, branch, last, ahead])
    if rows:
        view.tables.append(("Lines", ["Line", "Stage", "Branch", "Last commit", "New commits"], rows))
    waiting = pending(ctx, repo)
    if waiting:
        view.tables.append(("Merged here, not pushed", ["Branch", "Commit", "From", "By", "When"],
                            [[b, w["commit"][:10], ", ".join(w["from"]), w["by"], w["when"]]
                             for b, w in sorted(waiting.items())]))


# --- fields -------------------------------------------------------------------

def _choices(branches: list[str]) -> tuple:
    return tuple((b, b) for b in branches)


async def branch_params(ctx: Context, repo) -> list[Field]:
    return [Field("branch", "Branch", kind="select", required=True, choices=_choices(await known_branches(ctx, repo)))]


async def compare_params(ctx: Context, repo) -> list[Field]:
    branches = await known_branches(ctx, repo)
    first = repo.lines[0] if repo.lines else None
    return [Field("branch", "Commits of", kind="select", required=True, choices=_choices(branches),
                  default=(first.test or (first.develop or [""])[0]) if first else ""),
            Field("base", "Not in", kind="select", required=True, choices=_choices(branches),
                  default=first.production if first else "")]


async def merge_params(ctx: Context, repo) -> list[Field]:
    branches = await known_branches(ctx, repo)
    return [Field("sources", "Merge", kind="checklist", required=True, choices=_choices(branches)),
            Field("into", "Into", kind="select", required=True, choices=_choices(branches),
                  default=repo.lines[0].test if repo.lines else "")]


async def push_params(ctx: Context, repo) -> list[Field]:
    waiting = pending(ctx, repo)
    branches = list(waiting) + [b for b in await known_branches(ctx, repo) if b not in waiting]
    return [Field("branch", "To the branch", kind="select", required=True, choices=_choices(branches)),
            Field("commit", "Commit", kind="path", placeholder="the merge made here for that branch",
                  help="Empty: the merge made here and not pushed yet")]


async def new_branch_params(ctx: Context, repo) -> list[Field]:
    return [Field("name", "New branch", required=True),
            Field("start", "From", kind="select", required=True, choices=_choices(await known_branches(ctx, repo)))]


async def tag_params(ctx: Context, repo) -> list[Field]:
    return [Field("name", "Tag", required=True, placeholder="rel_2026.1.4"),
            Field("commit", "On", kind="path", required=True, placeholder="a branch, or a commit")]


# --- actions --------------------------------------------------------------------

async def fetch(ctx: Context, job: Job, repo, values: dict) -> dict:
    job.log(f"--- {repo.url}")
    await _fresh(ctx, job, repo)
    return {}


async def fetch_would(ctx: Context, repo, values: dict) -> Simulation:
    out = Simulation()
    path = path_of(ctx, repo)
    out.ok(f"The clone {path} brought up to date" if is_there(path)
           else f"The clone made in {path} (the whole history: a big repository takes a while)")
    return out


async def _differences(path: Path, repo, values: dict) -> list[str]:
    base, branch = [await buildsources.take_commit(repo, path, values[k]) for k in ("base", "branch")]
    here, there = await _missing(path, base, branch), await _missing(path, branch, base)

    def told(title: str, found: list[str]) -> list[str]:
        more = [f"… and {len(found) - SHOWN} more"] if len(found) > SHOWN else []
        return [title, *(f"  {c}" for c in found[:SHOWN]), *(f"  {m}" for m in more)]
    return told(f"{len(here)} commits of {values['branch']} are not in {values['base']}", here) \
        + told(f"{len(there)} commits of {values['base']} are not in {values['branch']}", there)


async def compare(ctx: Context, job: Job, repo, values: dict) -> dict:
    path = await _fresh(ctx, job, repo)
    return {"differences": "\n".join(await _differences(path, repo, values))}


async def compare_would(ctx: Context, repo, values: dict) -> Simulation:
    # it only looks: its simulation is the comparison itself
    out = Simulation()
    path = await _fresh_to_look(ctx, repo, out)
    if path is not None:
        told = await _differences(path, repo, values)
        for line in told:
            out.ok(line)
        out.outputs["differences"] = "\n".join(told)
    return out


async def take(ctx: Context, job: Job, repo, values: dict) -> dict:
    path = await _fresh(ctx, job, repo)
    return {"commit": await buildsources.take_commit(repo, path, values["branch"])}


async def take_would(ctx: Context, repo, values: dict) -> Simulation:
    out = Simulation()
    path = await _fresh_to_look(ctx, repo, out)
    if path is not None:
        out.outputs["commit"] = await buildsources.take_commit(repo, path, values["branch"])
        out.ok(f"{values['branch']} at {out.outputs['commit'][:10]}")
    return out


def _merge_asked(values: dict) -> tuple[list[str], str]:
    sources, into = values["sources"] or [], values["into"]
    if not sources:
        raise ActionRefused("Merge: choose at least a branch")
    if into in sources:
        raise ActionRefused(f"{into} is not merged into itself")
    return sources, into


async def _merge(ctx: Context, job: Job, repo, path: Path, values: dict, folder: str) -> tuple[str, list[str]]:
    sources, into = _merge_asked(values)
    async with buildsources.clone_lock(path):
        for source in sources:
            await buildsources.take_commit(repo, path, source)
        return await buildsources.merge_into(job, _git(ctx).builds_dir, f"{folder}-{repo.name}", repo, path,
                                             _git(ctx).options(), into, sources, sources[0], ctx.author, push=False)


async def merge(ctx: Context, job: Job, repo, values: dict) -> dict:
    _merge_asked(values)
    path = await _fresh(ctx, job, repo)
    commit, merged = await _merge(ctx, job, repo, path, values, "object")
    into = values["into"]
    waiting = pending(ctx, repo)
    if commit == await buildsources.tip(path, into):
        job.log(f"{into} has it all already: nothing to push")
        waiting.pop(into, None)
    else:
        waiting[into] = {"commit": commit, "from": merged or values["sources"], "by": ctx.user,
                         "when": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")}
        job.log(f"{into} is {commit} here: Push sends it")
    _save_pending(ctx, repo, waiting)
    return {"commit": commit}


async def merge_would(ctx: Context, repo, values: dict) -> Simulation:
    out = Simulation()
    sources, into = _merge_asked(values)
    path = await _fresh_to_look(ctx, repo, out)
    if path is None:
        return out
    there = await buildsources.tip(path, into)
    if there is None:
        out.warn(f"{into} is not there yet: it is made from {sources[0]}")
    for source in sources:
        commit = await buildsources.take_commit(repo, path, source)
        count = len(await _missing(path, there, commit)) if there else 0
        out.ok(f"{source}: {count} new commits for {into}" if count else
               f"{source}: {into} starts from it" if there is None else f"{source}: {into} has it all already")
    # the real merge, in a folder of its own thrown away: a conflict is JobFailed
    commit, merged = await _merge(ctx, _quiet(), repo, path, values, "simulate")
    if into in pending(ctx, repo):
        out.warn(f"A merge into {into} made here and not pushed yet is replaced by this one")
    if commit != there:
        out.ok("No conflict. Nothing is sent: Push does it")
    return out


async def _to_push(ctx: Context, repo, path: Path, values: dict) -> str:
    """The commit to send, present in the clone."""
    branch, commit = values["branch"], values["commit"]
    if not commit:
        waiting = pending(ctx, repo).get(branch)
        if waiting is None:
            raise JobFailed(f"no merge into {branch} waits here: merge first, or give the commit")
        commit = waiting["commit"]
    if not COMMIT_ID.fullmatch(commit):
        raise JobFailed(f"{commit!r} is not a whole commit (40 characters)")
    code, _ = await capture(["git", "-C", str(path), "cat-file", "-e", f"{commit}^{{commit}}"])
    if code:
        raise JobFailed(f"the clone of {repo.name} has no commit {commit}")
    return commit


async def push_role(ctx: Context, repo, values: dict) -> str:
    return repo.role_of(values["branch"])


async def push(ctx: Context, job: Job, repo, values: dict) -> dict:
    path = await _fresh(ctx, job, repo)
    commit, branch = await _to_push(ctx, repo, path, values), values["branch"]
    async with buildsources.clone_lock(path):
        await buildsources.push_commit(job, repo, path, _git(ctx).options(), commit, branch)
    waiting = pending(ctx, repo)
    if waiting.get(branch, {}).get("commit") == commit:
        del waiting[branch]
        _save_pending(ctx, repo, waiting)
    return {"commit": commit}


async def push_would(ctx: Context, repo, values: dict) -> Simulation:
    out = Simulation()
    path = await _fresh_to_look(ctx, repo, out)
    if path is None:
        return out
    commit, branch = await _to_push(ctx, repo, path, values), values["branch"]
    there = await buildsources.tip(path, branch)
    if there is None:
        out.warn(f"{branch} is a new branch there")
    elif there == commit:
        out.ok(f"{branch} is on {commit[:10]} already: nothing to send")
    elif not await _is_ancestor(path, there, commit):
        out.stop(f"{branch} moved on there: git would refuse the push. Merge again, then push")
    else:
        found = await _missing(path, there, commit)
        out.ok(f"{len(found)} commits sent to {branch}")
        for line in found[:SHOWN]:
            out.ok(f"  {line}")
    out.outputs["commit"] = commit
    return out


def _new_name(values: dict) -> str:
    from . import check_branch
    return check_branch(values["name"], "New branch")


async def branch(ctx: Context, job: Job, repo, values: dict) -> dict:
    name = _new_name(values)
    path = await _fresh(ctx, job, repo)
    async with buildsources.clone_lock(path):
        return {"commit": await buildsources.make_branch(job, repo, path, _git(ctx).options(), name, values["start"])}


async def branch_would(ctx: Context, repo, values: dict) -> Simulation:
    out, name = Simulation(), _new_name(values)
    path = await _fresh_to_look(ctx, repo, out)
    if path is None:
        return out
    start, there = await buildsources.take_commit(repo, path, values["start"]), await buildsources.tip(path, name)
    if there is None:
        out.ok(f"{name} made from {values['start']} ({start[:10]}) and pushed")
    elif there == start:
        out.ok(f"{name} is there already, on the same commit: nothing to do")
    else:
        out.stop(f"{name} is there already, on {there[:10]}: it is not moved")
    out.outputs["commit"] = start
    return out


async def _tagged(ctx: Context, repo, path: Path, values: dict) -> tuple[str, str]:
    name, on = values["name"], values["commit"]
    if not TAG.fullmatch(name) or ".." in name or name.endswith((".", ".lock")):
        raise ActionRefused(f"{name!r} is not a tag name (letters, digits, . _ -)")
    commit = on if COMMIT_ID.fullmatch(on) else await buildsources.take_commit(repo, path, on)
    code, _ = await capture(["git", "-C", str(path), "cat-file", "-e", f"{commit}^{{commit}}"])
    if code:
        raise JobFailed(f"the clone of {repo.name} has no commit {commit}")
    return name, commit


async def tag(ctx: Context, job: Job, repo, values: dict) -> dict:
    path = await _fresh(ctx, job, repo)
    name, commit = await _tagged(ctx, repo, path, values)
    async with buildsources.clone_lock(path):
        await buildsources.make_tag(job, repo, path, _git(ctx).options(), name, commit, ctx.author)
    return {"tag": name}


async def tag_would(ctx: Context, repo, values: dict) -> Simulation:
    out = Simulation()
    path = await _fresh_to_look(ctx, repo, out)
    if path is None:
        return out
    name, commit = await _tagged(ctx, repo, path, values)
    there = await buildsources.tag_commit(path, name)
    if there is None:
        out.ok(f"{name} put on {commit[:10]} and pushed")
    elif there == commit:
        out.ok(f"{name} is on {commit[:10]} already: nothing to do")
    else:
        out.stop(f"{name} is already on {there[:10]}: it is not moved")
    out.outputs["tag"] = name
    return out
