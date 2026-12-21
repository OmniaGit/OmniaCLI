# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Repository's actions on a working copy: a folder the servers run
from, or one added by hand. One action at a time on a folder, whoever uses
it: a job here holds the folder and every server that uses it, so none of
their own jobs runs meanwhile."""

from __future__ import annotations

from dataclasses import dataclass, field

from ... import buildsources, ops
from ...ops import capture, child_env
from ...serverops import folder_key
from ..api import ActionRefused, Context, Field, Job, JobFailed, Part, Simulation
from ..services import WorkingCopy

GIT_ENV = buildsources.GIT_ENV
FETCH_TIMEOUT = 300
SHOWN = 30
# the changed files a commit's dialog lists
MAX_FILES = 2000
# git status of a file a merge left in conflict
_CONFLICTS = ("DD", "AU", "UD", "UA", "DU", "AA", "UU")


@dataclass
class State:
    """A working copy as it is now."""

    error: str = ""
    branch: str = ""      # "" on no branch
    commit: str = ""
    last: str = ""        # the last commit, in words
    # (what, file): what as git status says it (M changed, D deleted, ? new)
    changes: list[tuple[str, str]] = field(default_factory=list)
    ahead: int | None = None    # against its remote's branch of the last fetch
    behind: int | None = None

    @property
    def tracked(self) -> list[tuple[str, str]]:
        return [c for c in self.changes if c[0] != "?"]


async def of(ctx: Context, repo) -> list[WorkingCopy]:
    """The servers' folders of this repository, then those added by hand."""
    git = ctx.services["git"]
    found = [c for c in await git.working_copies() if c.url and buildsources.repository_key(c.url) == repo.key]
    seen = {c.path for c in found}
    for path in repo.folders:
        if path not in seen:
            raw = await git.remote_url(path)
            copy = WorkingCopy(path, repo.name, git_options=git.options())
            try:
                copy.url = git.https(raw) if raw else ""
            except JobFailed:
                copy.url = ""
            if not path.is_dir():
                copy.why = "the folder does not exist"
            elif not copy.url or buildsources.repository_key(copy.url) != repo.key:
                copy.why = "it is not a working copy of this repository"
            found.append(copy)
    return found


async def _one(ctx: Context, repo) -> WorkingCopy:
    copy = next((c for c in await of(ctx, repo) if str(c.path) == ctx.part), None)
    if copy is None:
        raise JobFailed(f"{repo.name} has no working copy {ctx.part}")
    if copy.why:
        raise JobFailed(f"{copy.path}: {copy.why}")
    return copy


async def _git(copy: WorkingCopy, *args: str) -> str:
    code, out = await capture(["git", *args], cwd=copy.path)
    if code:
        raise JobFailed(f"{copy.path}: git {args[0]} failed: {out}")
    return out


async def state_of(copy: WorkingCopy) -> State:
    if not copy.path.is_dir():
        return State(error="the folder does not exist")
    code, out = await capture(["git", "log", "-1", "--format=%H%x00%h %cs %an: %s"], cwd=copy.path)
    if code:
        return State(error=out.splitlines()[0] if out else "not a git repository")
    commit, _, last = out.partition("\0")
    state = State(commit=commit, last=last)
    code, out = await capture(["git", "symbolic-ref", "-q", "--short", "HEAD"], cwd=copy.path)
    state.branch = out if code == 0 else ""
    # -z: the names as they are. ops.capture strips the ends: the first
    # entry's leading blank (" M") is put back by its length
    code, out = await capture(["git", "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"],
                              cwd=copy.path, timeout=60)
    if code:
        state.error = out
        return state
    for i, entry in enumerate(e for e in out.split("\0") if e):
        if i == 0 and len(entry) > 2 and entry[2] != " ":
            entry = " " + entry
        what = "U" if entry[:2] in _CONFLICTS else entry[:2].strip()[:1]
        state.changes.append((what, entry[3:]))
    if state.branch:
        code, out = await capture(["git", "rev-list", "--left-right", "--count",
                                   f"HEAD...refs/remotes/{copy.remote}/{state.branch}"], cwd=copy.path)
        if code == 0:
            state.ahead, state.behind = (int(n) for n in out.split())
    return state


def _users(copy: WorkingCopy) -> str:
    return ", ".join(dict.fromkeys(u.server for u in copy.used))


async def describe(repo, copy: WorkingCopy, part: Part) -> None:
    part.facts.append(("Used by", _users(copy) or "no server: added by hand"))
    if copy.why:
        part.notes.append(("stop", copy.why))
        return
    state = await state_of(copy)
    if state.error:
        part.notes.append(("stop", state.error))
        return
    stage = repo.stage_of(state.branch)
    part.facts += [("Branch", (state.branch or "none (a commit checked out)") + (f" ({stage})" if stage else "")),
                   ("Last commit", state.last)]
    if state.ahead is not None:
        said = [f"{state.ahead} to push"] * bool(state.ahead) + [f"{state.behind} to pull"] * bool(state.behind)
        part.facts.append(("At the last fetch", ", ".join(said) or "as its remote"))
    if state.changes:
        new = len(state.changes) - len(state.tracked)
        part.facts.append(("Not committed", ", ".join([f"{len(state.tracked)} files changed"] * bool(state.tracked)
                                                      + [f"{new} new"] * bool(new))))
    for use in copy.used:
        if use.branch != state.branch:
            part.notes.append(("warn", f"{use.key} expects the branch {use.branch}"))


async def locks(ctx: Context, repo, values: dict) -> list[str]:
    copy = await _one(ctx, repo)
    return [folder_key(copy.path), *(u.key for u in copy.used)]


async def _on_branch(copy: WorkingCopy) -> State:
    state = await state_of(copy)
    if state.error:
        raise JobFailed(f"{copy.path}: {state.error}")
    if not state.branch:
        raise JobFailed(f"{copy.path} is on no branch: change its branch first")
    return state


# --- pull -------------------------------------------------------------------------

def _to_pull(copy: WorkingCopy, state: State):
    """The working copy as ops.pull_repository takes it: on the branch its
    servers expect (it refuses another one)."""
    expected = state.branch if not copy.used or state.branch in copy.branches else copy.branches[0]
    # a server that pulls by itself wants no local change (Instance.keeps_local_changes)
    return copy.repository(expected), all(u.keeps_changes for u in copy.used)


async def pull(ctx: Context, job: Job, repo, values: dict) -> dict:
    copy = await _one(ctx, repo)
    target, keep = _to_pull(copy, await _on_branch(copy))
    if len(copy.used) > 1:
        job.log(f"{copy.path} is used by {_users(copy)}")
    moved = await ops.pull_repository(job, target, keep_changes=keep)
    if moved and copy.used:
        job.log("The servers that use it run the new code after their restart (and module update)")
    return {"commit": await _git(copy, "rev-parse", "HEAD")}


async def pull_would(ctx: Context, repo, values: dict) -> Simulation:
    out = Simulation()
    copy = await _one(ctx, repo)
    state = await _on_branch(copy)
    target, keep = _to_pull(copy, state)
    if target.branch != state.branch:
        out.stop(f"It is on {state.branch}, its servers expect {target.branch}")
        return out
    if copy.used:
        out.warn(f"This folder is the code of {_users(copy)}: " + ("all of them get" if len(copy.used) > 1 else "it gets")
                 + " the new commits at the next restart")
    if state.tracked:
        text = f"{len(state.tracked)} files changed and not committed"
        if keep:
            out.warn(f"{text}: kept, git refuses the pull if it would overwrite one")
        else:
            out.stop(f"{text}: commit them first")
    code, said = await capture(target.git("fetch", copy.remote, state.branch), cwd=copy.path, timeout=FETCH_TIMEOUT,
                               env=child_env(GIT_ENV))
    if code:
        raise JobFailed(f"git fetch failed: {said.splitlines()[-1] if said else code}")
    code, _ = await capture(["git", "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD"], cwd=copy.path)
    coming = (await _git(copy, "log", "--format=%h %cs %an: %s", "HEAD..FETCH_HEAD")).splitlines()
    if not coming:
        out.ok("Up to date: nothing to pull")
    elif code:
        out.stop(f"{state.branch} went two ways: this folder has commits its remote has not, and "
                 f"{len(coming)} are to pull. Merge them by hand")
    else:
        out.ok(f"{len(coming)} commits to pull")
        for line in coming[:SHOWN]:
            out.ok(f"  {line}")
    out.outputs["commit"] = await _git(copy, "rev-parse", "FETCH_HEAD" if coming and not code else "HEAD")
    return out


# --- commit -----------------------------------------------------------------------

async def commit_params(ctx: Context, repo) -> list[Field]:
    state = await _on_branch(await _one(ctx, repo))
    words = {"?": "new", "D": "deleted", "A": "new", "U": "in conflict"}
    return [Field("message", "Message", required=True),
            Field("files", "Files", kind="checklist", required=True,
                  choices=tuple((f, f"{f} ({words.get(w, 'changed')})") for w, f in state.changes[:MAX_FILES]))]


async def _commit_asked(copy: WorkingCopy, values: dict) -> State:
    if not values["files"]:
        raise ActionRefused("Commit: choose the files")
    state = await _on_branch(copy)
    if any(w == "U" for w, _ in state.changes):
        raise JobFailed(f"{copy.path} has a merge with conflicts: finish it by hand")
    code, _ = await capture(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=copy.path)
    if code == 0:
        raise JobFailed(f"{copy.path} has a merge not finished: finish it by hand")
    return state


async def commit(ctx: Context, job: Job, repo, values: dict) -> dict:
    copy = await _one(ctx, repo)
    state = await _commit_asked(copy, values)
    files, (name, email) = values["files"], ctx.author
    who = child_env({**GIT_ENV, "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                     "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email})
    # the names as they are, no pattern; what else was staged stays staged
    await ops.run(job, ["git", "--literal-pathspecs", "add", "-A", "--", *files], cwd=copy.path)
    await ops.run(job, ["git", "--literal-pathspecs", "commit", "-m", values["message"], "--", *files],
                  cwd=copy.path, env=who)
    made = await _git(copy, "rev-parse", "HEAD")
    job.log(f"{made} on {state.branch}: Push sends it")
    return {"commit": made}


async def commit_would(ctx: Context, repo, values: dict) -> Simulation:
    out = Simulation()
    copy = await _one(ctx, repo)
    state = await _commit_asked(copy, values)
    left = len(state.changes) - len(values["files"])
    out.ok(f"{len(values['files'])} files in a commit on {state.branch}, by {ctx.user} <{ctx.email}>")
    if left:
        out.warn(f"{left} other files stay not committed")
    out.ok("Nothing is sent: Push does it")
    return out


# --- push -------------------------------------------------------------------------

async def push_role(ctx: Context, repo, values: dict) -> str:
    return repo.role_of((await _on_branch(await _one(ctx, repo))).branch)


async def push(ctx: Context, job: Job, repo, values: dict) -> dict:
    copy = await _one(ctx, repo)
    state = await _on_branch(copy)
    target = copy.repository(state.branch)
    await ops.run(job, target.git("push", copy.remote, f"HEAD:refs/heads/{state.branch}"), cwd=copy.path,
                  timeout=FETCH_TIMEOUT, env=child_env(GIT_ENV))
    return {"commit": state.commit}


async def push_would(ctx: Context, repo, values: dict) -> Simulation:
    out = Simulation()
    copy = await _one(ctx, repo)
    state = await _on_branch(copy)
    target = copy.repository(state.branch)
    out.outputs["commit"] = state.commit
    if state.changes:
        out.warn(f"{len(state.changes)} files not committed are not sent")
    code, said = await capture(target.git("ls-remote", "--heads", copy.remote, f"refs/heads/{state.branch}"),
                               cwd=copy.path, timeout=FETCH_TIMEOUT, env=child_env(GIT_ENV))
    if code:
        raise JobFailed(f"{copy.remote} cannot be reached: {said.splitlines()[-1] if said else code}")
    if not said:
        out.warn(f"{state.branch} is a new branch there")
        return out
    code, said = await capture(target.git("fetch", copy.remote, state.branch), cwd=copy.path, timeout=FETCH_TIMEOUT,
                               env=child_env(GIT_ENV))
    if code:
        raise JobFailed(f"git fetch failed: {said.splitlines()[-1] if said else code}")
    code, _ = await capture(["git", "merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD"], cwd=copy.path)
    if code:
        out.stop(f"{state.branch} moved on there: git would refuse the push. Pull first")
        return out
    going = (await _git(copy, "log", "--format=%h %cs %an: %s", "FETCH_HEAD..HEAD")).splitlines()
    out.ok(f"{len(going)} commits sent to {state.branch}" if going else "Nothing to send")
    for line in going[:SHOWN]:
        out.ok(f"  {line}")
    return out


# --- another branch ---------------------------------------------------------------

async def switch_params(ctx: Context, repo) -> list[Field]:
    copy = await _one(ctx, repo)
    out = await _git(copy, "for-each-ref", "--format=%(refname)", "refs/heads", f"refs/remotes/{copy.remote}")
    prefixes = ("refs/heads/", f"refs/remotes/{copy.remote}/")
    names = {ref[len(p):] for ref in out.splitlines() for p in prefixes if ref.startswith(p)} - {"HEAD"}
    # the lines' branches first, those there
    first = [b for b in repo.branches() if b in names]
    return [Field("branch", "Branch", kind="select", required=True,
                  choices=tuple((b, b) for b in [*first, *sorted(names - set(first))]),
                  help="Those of the last fetch")]


async def _can_switch(copy: WorkingCopy, values: dict) -> State:
    state = await state_of(copy)
    if state.error:
        raise JobFailed(f"{copy.path}: {state.error}")
    if state.tracked:
        raise JobFailed(f"{copy.path} has {len(state.tracked)} files changed and not committed: commit them first")
    return state


async def switch(ctx: Context, job: Job, repo, values: dict) -> dict:
    copy = await _one(ctx, repo)
    await _can_switch(copy, values)
    # a branch only its remote has is made here, following it
    await ops.run(job, ["git", "switch", values["branch"]], cwd=copy.path)
    await ops.update_submodules(job, copy.repository(values["branch"]))
    return {"commit": await _git(copy, "rev-parse", "HEAD")}


async def switch_would(ctx: Context, repo, values: dict) -> Simulation:
    out = Simulation()
    copy = await _one(ctx, repo)
    state = await _can_switch(copy, values)
    branch = values["branch"]
    if branch == state.branch:
        out.ok(f"It is on {branch} already")
    else:
        out.ok(f"From {state.branch or state.commit[:10]} to {branch}")
        if copy.used:
            out.warn(f"This folder is the code of {_users(copy)}: they run {branch} from the next restart")
    for use in copy.used:
        if use.branch != branch:
            out.warn(f"{use.key} expects {use.branch}: its pulls are refused until its settings name {branch}")
    return out
