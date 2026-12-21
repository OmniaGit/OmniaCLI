# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Recipe (objects/recipe): what a product needs and the blocks that
make it, run in one of the three stages, chosen at the run.

Its repositories are lines of the Repository objects, so the stage says the
branches: develop the newest develop branch, test the test branch with the
develop ones merged into it, production the production branch with the test
one merged into it. Their commits are taken once, before the first block;
every block works on those, or on what the merge made of them.

    merge    the stage's merge, in OmniaCLI's clones only (develop has none)
    recipe   another recipe, made in the same stage: its last build when
             nothing changed since, else built now, a job of its own with
             its own version, history and tag; the run blocks after it find
             its files in {inputs}\\<block>
    run      steps in a build machine, a job of its own: the sources
             exported there, the virtualenv, the tools; files: what of
             {output} it makes
    check    the junit results of a run block before it
    approve  an admin answers on the run's page
    push     the merges sent to their branches: a fast-forward only, every
             repository looked at before the first is sent
    tag      <stage>_<product>_<version> on the commits, pushed
    copy     the files of the run blocks before it, named as their stage
             wants (builds.NAMES), into a space or a folder of this host

No path of a computer is written in it: {repo:<name>} is the sources of a
Repository object, {machine:<name>} a variable of the machine that does the
block, {space:<name>} a shared space of the OmniaCLI that runs it, and
{output}, {local}, {tools}, {python}, {cmd} are OmniaCLI's (buildsources.py).

A block may be of some stages only: in the others it is passed, and the
lines after it go on.

A machine of a linked OmniaCLI takes the sources from the repositories by
itself: a merge not pushed yet reaches it on a branch of this run alone
(omniacli/<job>), deleted when the run ends.

The version, <year>.1.<n>, is the next of the recipe's history
(buildhistory.py): the same history a recipe of the Recipes page of the same
name has, so its numbers go on and the recipes that take its results
(buildinputs.py) find them. A run is a success there only when every block
ended well."""

from __future__ import annotations

import asyncio
import datetime
import fnmatch
import hashlib
import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from . import buildhistory, buildinputs, builds, buildsources, flowrun, flows, gitcredentials, recipetimes
from .config import ConfigError
from .jobs import SUCCESS, Job, JobFailed, duration_text
from .machinebalance import choose
from .ops import capture
from .spaceops import SpaceRefused
from .virtualmachines import MachineRef

STAGES = builds.KINDS  # develop, test, production
MERGE, SUB, RUN, CHECK, APPROVE, PUSH, TAG, COPY = KINDS = ("merge", "recipe", "run", "check", "approve", "push", "tag",
                                                             "copy")
# what is done with a recipe used here that has changes not pushed
STOP, LAST, PUSHED = "stop", "last", "pushed"
# in COPY's detail: a space, and a folder of it
SPACE = re.compile(r"\{space:([a-z0-9][a-z0-9_-]{0,31})\}(/.*)?")
# the sources of one of its Repository objects, by its name
REPO = re.compile(r"\{repo:([^{}]*)\}")
# a path of one computer: C:\..., \\server\..., /home/...
ABSOLUTE = re.compile(r"(?<![A-Za-z0-9}])[A-Za-z]:[\\/]|(?<![^\s\"'=;,:])\\\\[A-Za-z0-9]|^/[^/\s]+/")
KIND = "recipe"  # of its jobs (jobs.KINDS)


@dataclass
class Source:
    repository: str  # the Repository object
    line: str
    folder: str      # its folder in {sources}


@dataclass
class Step:
    block: str
    label: str
    script: str
    args: str = ""
    timeout: int = 3600
    desktop: bool = False


@dataclass
class Block:
    name: str
    kind: str
    # the lines that bring here, as the form has them: "tests, build always"
    after: str = ""
    stages: tuple = STAGES
    files: str = ""
    detail: str = ""

    def said(self) -> str:
        """What it does, for the drawing."""
        text = {MERGE: "merge", SUB: f"the recipe {self.detail}",
                RUN: f"run, makes {self.files}" if self.files else "run", CHECK: self.detail,
                APPROVE: self.detail, PUSH: "push", TAG: "tag", COPY: f"copy to {self.detail}"}[self.kind]
        return text + ("" if self.stages == STAGES else f" ({', '.join(self.stages)})")


@dataclass
class Recipe:
    name: str
    product: str
    sources: list[Source] = field(default_factory=list)
    # machine names (<link>:<name>) and balancer:<name>
    machines: list[str] = field(default_factory=list)
    python: str = ""
    requirements: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    first_number: int = 1
    blocks: list[Block] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    graph: "flows.Flow | None" = None
    # of what it is made of, for the history: whether it changed since a build
    fingerprint: str = ""

    def block(self, name: str) -> Block:
        return next(b for b in self.blocks if b.name == name)

    def active(self, stage: str, kind: str) -> bool:
        return any(b.kind == kind and stage in b.stages for b in self.blocks)

    def merges(self, stage: str) -> bool:
        return stage != "develop" and self.active(stage, MERGE)

    def before(self, block: Block, kind: str) -> list[Block]:
        """The blocks of a kind before it, by the lines."""
        found = (self.block(n) for n in self.graph.ancestors(block.name))
        return [b for b in found if b.kind == kind]


@dataclass
class Sub:
    """A recipe with what it needs, as the objects say now: the one that is
    run, and each one its blocks use."""

    recipe: Recipe
    repositories: list
    refs: list[MachineRef]
    # {block: the recipe it uses}
    uses: "dict[str, Sub]" = field(default_factory=dict)
    # its working copies with changes that are not pushed, in words
    pending: list[str] = field(default_factory=list)

    def unsent(self, stage: str) -> list[str]:
        """What is not pushed of the recipes used in stage, theirs too."""
        out = []
        for block, sub in self.uses.items():
            if stage in self.recipe.block(block).stages:
                out += [f"{sub.recipe.name}: {text}" for text in sub.pending] + sub.unsent(stage)
        return list(dict.fromkeys(out))


def locks(name: str) -> list[str]:
    """One run of a recipe at a time; build/<name>: a recipe of the Recipes
    page of this name shares its numbers."""
    return [f"object/recipe/{name}", f"build/{name}"]


def absolute(recipe: Recipe) -> list[str]:
    """Where it writes a path of one computer, in words."""
    found = [("the Python", recipe.python), *((f"the variable {k}", v) for k, v in recipe.env.items())]
    for step in recipe.steps:
        found += [(f"the step {step.label or step.block}", text) for text in (step.script, step.args)]
    return [*(f"{where}: {text}" for where, text in found if ABSOLUTE.search(text)),
            *(f"the block {b.name}: {b.detail}" for b in recipe.blocks if b.kind == COPY and b.detail[:1] == "/")]


def with_sources(text: str, recipe: Recipe, where: str, root: str = "{sources}\\") -> str:
    """text with each {repo:<name>} as its folder of the sources."""
    def folder(match) -> str:
        named = [s.folder for s in recipe.sources if s.repository == match.group(1)]
        if len(named) != 1:
            raise ConfigError(f"{where}: {match.group(0)} is " + ("two repositories of it" if named else
                              "none of its repositories") + f" ({', '.join(s.repository for s in recipe.sources)})")
        return root + named[0]
    return REPO.sub(folder, text)


def check_of(block: Block, where: str) -> "flows.CheckBlock":
    """"tests failures <= 0": the block it reads and the condition."""
    read, _, junit = block.detail.partition(" ")
    return flows.parse_check({"check": read, "junit": junit}, where)


def approve_of(block: Block, where: str) -> "flows.ApproveBlock":
    """"24h The question", or the question alone."""
    first, _, rest = block.detail.partition(" ")
    timed = bool(rest) and bool(flows.WITHIN.fullmatch(first))
    return flows.parse_approve({"approve": rest if timed else block.detail,
                                **({"within": first} if timed else {})}, where)


def build_of(recipe: Recipe, block: Block, repositories: list, refs: list[MachineRef],
             versions: dict[str, str] | None = None) -> "builds.Build":
    """The recipe of builds.py a run block is: its sources at the commits
    given, its steps, no number, tag nor publishing of its own (type test).
    versions: {recipe block before it: the version taken}, its inputs;
    None: not known yet."""
    where = f"{recipe.name}, {block.name}"

    def own(text: str) -> str:
        return with_sources(text, recipe, where)
    inputs = {b.name: {"recipe": b.detail, "version": (versions or {}).get(b.name, "")}
              for b in recipe.before(block, SUB) if versions is None or b.name in versions}
    data = {
        "label": f"{recipe.name}, {block.name}", "type": "test",
        "inputs": inputs, "version_of": next(iter(inputs), ""),
        "build_on": [builds.str_ref(r) for r in refs],
        "repositories": {r.name: r.to_dict() for r in repositories},
        "venv": {"python": recipe.python, "requirements": [
            with_sources(r, recipe, where, "") for r in recipe.requirements]} if recipe.python else None,
        "tools": recipe.tools, "env": {k: own(v) for k, v in recipe.env.items()},
        "results": block.files or "*",
        "steps": [{"label": s.label, "script": own(s.script), "args": [own(a) for a in words(s.args, s.block)],
                   "timeout": s.timeout,
                   **({"desktop": True} if s.desktop else {})} for s in recipe.steps if s.block == block.name]}
    return builds.parse_build(f"{recipe.name}.{block.name}", {k: v for k, v in data.items() if v})


def words(text: str, where: str) -> list[str]:
    """The arguments of a step: split at spaces, "…" kept whole, and a \\ is
    only itself (they are Windows paths)."""
    lex = shlex.shlex(text, posix=True, punctuation_chars=False)
    lex.whitespace_split, lex.escape, lex.commenters, lex.quotes = True, "", "", '"'
    try:
        return list(lex)
    except ValueError as exc:
        raise ConfigError(f"{where}: {exc}") from None


def fingerprint(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


@dataclass
class Recipes:
    """What a run needs of the application (app.py)."""

    settings: Any
    jobs: Any
    spaces: Any     # spaceops.Spaces
    balance: Any    # machinebalance.Balance
    # build_job(build, source, kind=, flow=, title=) -> Job
    build_job: Callable[..., Job]
    # ask(job, block, its state, flows.ApproveBlock): JobFailed when refused (async)
    ask: Callable[..., Awaitable[None]]
    # held while the builds' histories change
    history_lock: asyncio.Lock

    @property
    def builds_dir(self) -> Path:
        return self.settings.builds_dir

    def history(self, name: str) -> list[dict]:
        return buildhistory.load(self.builds_dir, name)

    def times(self, recipe: Recipe, machine: str = "") -> tuple[list[dict], list[dict], dict]:
        """The runs that ended (their lines of the history), how long their
        blocks took and how long each is expected to take (recipetimes.py)."""
        children = {b.name: buildhistory.load(self.builds_dir, f"{recipe.name}.{b.name}")
                    for b in recipe.blocks if b.kind == RUN}
        found = [(e, recipetimes.of_run(e, children)) for e in self.history(recipe.name) if e.get("finished")]
        # the old recipe of this name has no block to tell
        found = [(e, run) for e, run in found if run]
        runs = [run for _, run in found]
        return [e for e, _ in found], runs, recipetimes.expected(
            runs, machine, tuple(b.name for b in recipe.blocks if b.kind == APPROVE))

    def _options(self) -> tuple:
        try:
            return gitcredentials.builds_options(self.settings.credentials_file)
        except gitcredentials.CredentialError as exc:
            raise JobFailed(f"the builds' git credentials: {exc}") from None

    def folder_of(self, recipe: Recipe, block: Block) -> Path:
        """The output of a run block, on this host."""
        return buildsources.work_dir(self.builds_dir, f"{recipe.name}.{block.name}") / "output"

    def destination(self, detail: str, who: Any = None) -> Path:
        """Where a copy goes; JobFailed when it cannot be used."""
        match = SPACE.fullmatch(detail)
        if match is None:
            return Path(detail)
        try:
            if who is not None:
                self.spaces.allow(who, match.group(1), "write")
            return self.spaces.root(match.group(1)) / (match.group(2) or "").strip("/")
        except SpaceRefused as exc:
            raise JobFailed(str(exc)) from None

    async def ordered(self, refs: list[MachineRef], user: str) -> list[MachineRef]:
        """The machines, the least loaded of those free first: a run takes
        the first it can."""
        chosen = choose(await self.balance.look(refs, user)) if len(refs) > 1 else None
        return [chosen.ref, *(r for r in refs if r != chosen.ref)] if chosen else refs

    # --- the repositories ----------------------------------------------------

    @staticmethod
    def _merge_plan(repo, stage: str) -> tuple[str, list[str], str | None]:
        """(into, the branches merged, what a new one is made from)."""
        return (repo.candidate, repo.dev_branches, repo.branch) if stage == "test" \
            else (repo.branch, [repo.candidate], None)

    async def _take(self, job: Job, repositories: list, stage: str) -> dict[str, dict]:
        """The commit of each repository for the stage, as its branches are now."""
        options, found = self._options(), {}
        for repo in repositories:
            job.log(f"--- {repo.name}: {repo.url}")
            path = await buildsources.update_mirror(job, self.builds_dir, repo.url, options)
            branch, commit = await buildsources.stage_commit(job, repo, path, stage)
            found[repo.name] = {"branch": branch, "commit": commit}
        return found

    async def _merge(self, job: Job, repositories: list, stage: str, author: tuple[str, str], run: str,
                     only: "Callable[[str], bool]" = lambda name: True) -> dict[str, dict]:
        """The stage's merge of each repository, here only."""
        options, found = self._options(), {}
        for repo in repositories:
            if not only(repo.name):
                continue
            path = buildsources.mirror_path(self.builds_dir, repo.url)
            into, merging, start = self._merge_plan(repo, stage)
            async with buildsources.clone_lock(path):
                before = await buildsources.tip(path, into)
                commit, merged = await buildsources.merge_into(job, self.builds_dir, run, repo, path, options, into,
                                                               merging, start, author, push=False)
            found[repo.name] = {"branch": into, "commit": commit, **({"merged": merged} if merged else {}),
                                **({"to_push": True} if commit != before else {})}
        return found

    async def _push(self, job: Job, repositories: list, sources: dict[str, dict]) -> list[str]:
        """The merges sent; first every branch is looked at, so that one that
        moved keeps them all."""
        options, ready = self._options(), []
        for repo in repositories:
            made = sources[repo.name]
            if not made.get("to_push"):
                continue
            path = await buildsources.update_mirror(job, self.builds_dir, repo.url, options)
            there = await buildsources.tip(path, made["branch"])
            if there is not None:
                code, _ = await capture(["git", "-C", str(path), "merge-base", "--is-ancestor", there,
                                         made["commit"]])
                if code:
                    raise JobFailed(f"{repo.name}: {made['branch']} moved while it ran ({there} is not in what was "
                                    "merged): nothing was pushed, run it again")
            ready.append((repo, path))
        for repo, path in ready:
            made = sources[repo.name]
            async with buildsources.clone_lock(path):
                await buildsources.push_commit(job, repo, path, options, made["commit"], made["branch"])
            made.pop("to_push")
            job.log(f"{repo.name}: {made['branch']} is {made['commit']}")
        return [repo.name for repo, _ in ready]

    async def _lend(self, job: Job, repositories: list, sources: dict[str, dict], branch: str,
                    lent: dict[str, str]) -> None:
        """The merges not pushed yet on a branch of this run, for a linked
        OmniaCLI; lent: {repository: the commit there}."""
        for repo in repositories:
            made = sources[repo.name]
            if made.get("to_push") and lent.get(repo.name) != made["commit"]:
                job.log(f"{repo.name}: {made['commit']} on {branch} until the run ends")
                lent[repo.name] = made["commit"]
                await buildsources.run_git_push(job, self._options(),
                                                buildsources.mirror_path(self.builds_dir, repo.url), repo.url,
                                                f"{made['commit']}:refs/heads/{branch}")

    async def _take_back(self, job: Job, repositories: list, branch: str, lent: dict[str, str]) -> None:
        for repo in repositories:
            if repo.name not in lent:
                continue
            try:
                await buildsources.run_git_push(job, self._options(),
                                                buildsources.mirror_path(self.builds_dir, repo.url), repo.url,
                                                f":refs/heads/{branch}")
                job.log(f"{repo.name}: {branch} deleted")
            except (JobFailed, OSError) as exc:
                job.log(f"WARNING: {repo.name}: {branch} is still there, delete it by hand: {exc}")

    # --- the recipes it uses -----------------------------------------------------

    async def _stale(self, job: Job, sub: Sub, stage: str) -> tuple[str, str]:
        """(the version of its last build of the stage, why it is not enough:
        "" when nothing changed since)."""
        recipe = sub.recipe
        last = next((e for e in reversed(self.history(recipe.name)) if e.get("status") == SUCCESS
                     and buildhistory.kind_of(e) == stage and e.get("type", "build") == "build"), None)
        if last is None:
            return "", f"never made in {stage}"
        version = str(last["version"])
        if last.get("fingerprint") != recipe.fingerprint:
            return version, f"the recipe changed since {version}"
        taken = {i.get("name"): i.get("version") for i in last.get("inputs") or []}
        for block, inner in sub.uses.items():
            if stage not in recipe.block(block).stages:
                continue
            there, why = await self._stale(job, inner, stage)
            if why or there != taken.get(block):
                return version, f"{inner.recipe.name}, which it uses, " + (f"is to be made ({why})" if why else
                                                                           f"is {there} now")
        options = self._options()
        for repo in sub.repositories:
            path = await buildsources.update_mirror(job, self.builds_dir, repo.url, options)
            commit = (await buildsources.stage_commit(job, repo, path, stage))[1]
            if commit != ((last.get("sources") or {}).get(repo.name) or {}).get("commit"):
                return version, f"new commits in {repo.name} since {version}"
            for branch in self._merge_plan(repo, stage)[1] if recipe.merges(stage) else ():
                if await buildsources.tip(path, branch) is None:
                    continue
                code, _ = await capture(["git", "-C", str(path), "merge-base", "--is-ancestor",
                                         f"refs/heads/{branch}", commit])
                if code:
                    return version, f"{repo.name}: {branch} has commits to merge"
        try:
            await self._files(recipe.name, version, stage)
        except JobFailed as exc:
            return version, str(exc)
        return version, ""

    async def _files(self, name: str, version: str, stage: str) -> list[dict]:
        """What a build of a recipe published; JobFailed when it is gone or
        is not what was made."""
        given = builds.Recipe([], [], inputs=[builds.Input(name, name, version)])
        return (await asyncio.to_thread(buildinputs.resolve, self.builds_dir, given, stage))[0]["files"]

    async def _use(self, job: Job, block: Block, sub: Sub, stage: str, unsent: str, entry: dict,
                   author: tuple[str, str], who: Any) -> dict:
        """The recipe of a block: its last build, or one made now."""
        name = sub.recipe.name
        version, why = await self._stale(job, sub, stage)
        if unsent == LAST and (sub.pending or sub.unsent(stage)):
            if not version:
                raise JobFailed(f"{name} was never made in {stage}: there is no last build to take")
            why = ""
        made = {}
        if why:
            job.log(f"--- {block.name}: {name} is made now, {why}")
            one = self.start(sub, stage, f"recipe {job.title}: {job.source}", author, who, unsent)
            entry["job"] = one.id
            await flowrun.child(job, self.jobs, one, job.title)
            if one.status != SUCCESS:
                return {"status": one.status, "error": one.error or "no reason given"}
            version = one.result["version"]
        else:
            # it took nothing of the time it takes to be made
            made = {"taken": version}
        files = await self._files(name, version, stage)
        job.result["inputs"] = [*job.result.get("inputs", []),
                                {"name": block.name, "recipe": name, "version": version, "kind": stage}]
        return {**made, "version": version, "said": f"{name} {version}, " + ("made now" if why else "its last build")
                + ": " + ", ".join(f["name"] for f in files)}

    def start(self, sub: Sub, stage: str, source: str, author: tuple[str, str], who: Any, unsent: str) -> Job:
        """A run of a recipe another one uses, as its own Run starts it."""
        name = sub.recipe.name

        async def made(job: Job) -> None:
            job.result = {"object": {"type": KIND, "name": name, "action": "run"}, "outputs": {}}
            job.result["outputs"] = await self.run(job, sub, stage, author, who, unsent)
        return self.jobs.submit(f"{name} ({stage})", locks(name), source, made, kind=KIND)

    # --- a run ------------------------------------------------------------------

    async def run(self, job: Job, sub: Sub, stage: str, author: tuple[str, str], who: Any,
                  unsent: str = STOP) -> dict:
        """The recipe made in stage: {version, commits, files}. unsent: what
        is done when a recipe it uses has changes not pushed."""
        recipe, repositories, refs = sub.recipe, sub.repositories, sub.refs
        waiting = sub.unsent(stage)
        if waiting and unsent == STOP:
            raise JobFailed(f"nothing was started, there are changes not pushed: {'; '.join(waiting)}. Push them, or "
                            "run it again choosing the last build or what is pushed")
        for text in waiting:
            job.log(f"WARNING: not pushed: {text}")
        if recipe.merges(stage) and not author[1]:
            raise JobFailed("its merges are signed by who runs it: a user with an email (Users page) runs it")
        async with self.history_lock:
            version = await asyncio.to_thread(buildhistory.start, self.builds_dir, recipe.name, job.id, stage, None,
                                              "", recipe.first_number)
        state = {b.name: {"said": b.said(), "status": "waiting",
                          **({"approve": approve_of(b, b.name).question} if b.kind == APPROVE else {})}
                 for b in recipe.blocks}
        expect = (await asyncio.to_thread(self.times, recipe, builds.str_ref(refs[0]) if len(refs) == 1 else ""))[2]
        for name, took in expect.items():
            if name in state and self._does(recipe.block(name), stage):
                state[name]["expected"] = round(took.seconds, 1)
        job.result = {**(job.result or {}), "kind": stage, "version": version, "blocks": state,
                      "fingerprint": recipe.fingerprint, "chart": self.chart(recipe)}
        job.log(f"--- {recipe.name} {version}, {stage}: "
                + " | ".join(", ".join(column) for column in recipe.graph.columns()))
        tag = buildsources.tag_name(stage, recipe.product, version)
        lent: dict[str, str] = {}
        lending = f"omniacli/{job.id}"
        made: list[Path] = []      # every file of the run blocks
        status, error = "failed", None
        try:
            job.log("--- the sources, taken once for the whole run")
            sources = job.result["sources"] = await self._take(job, repositories, stage)

            async def begin(name: str) -> dict:
                block, entry = recipe.block(name), state[name]
                if not self._does(block, stage):
                    return {"status": flowrun.PASSED, "said": f"not of a {stage} run"}
                entry["job"] = job.id
                job.log(f"--- {name}: {block.said()}")
                if block.kind == MERGE:
                    sources.update(await self._merge(job, repositories, stage, author, recipe.name))
                    return {}
                if block.kind == SUB:
                    return await self._use(job, block, sub.uses[name], stage, unsent, entry, author, who)
                if block.kind == PUSH:
                    sent = await self._push(job, repositories, sources)
                    return {"said": ", ".join(sent) or "nothing to push"}
                if block.kind == TAG:
                    await buildsources.tag_sources(job, self.builds_dir, SimpleNamespace(repositories=repositories),
                                                   sources, tag, self._options())
                    job.result["tagged"] = tag
                    return {"said": tag}
                if block.kind == APPROVE:
                    await self.ask(job, name, entry, approve_of(block, name))
                    return {}
                if block.kind == CHECK:
                    return {"said": self._check(recipe, block, state)}
                if block.kind == COPY:
                    copied = await self._copy(recipe, block, state, stage, version, who)
                    job.result["published"] = [*job.result.get("published", []), *map(str, copied)]
                    return {"said": ", ".join(p.name for p in copied)}
                return await self._run_block(job, recipe, block, stage, version, repositories, refs, sources, entry,
                                             lending, lent, made, who)
            await flowrun.run(job, recipe.graph, state, begin)
            status = SUCCESS
        except asyncio.CancelledError:
            status = "stopped"
            raise
        except Exception as exc:
            error = str(exc)
            raise
        finally:
            await self._take_back(job, repositories, lending, lent)
            job.result["times"] = {b: {"status": s["status"], "seconds": s["seconds"]} for b, s in state.items()
                                   if "seconds" in s and "taken" not in s}
            async with self.history_lock:
                await asyncio.to_thread(buildhistory.finish, self.builds_dir, recipe.name, version, status,
                                        job.result, error, made, job.id)
        return {"version": version, "commits": {n: s["commit"] for n, s in sources.items()},
                "files": job.result.get("published", [])}

    @staticmethod
    def _does(block: Block, stage: str) -> bool:
        """Whether a run in that stage does the block, or passes it."""
        return stage in block.stages and not (block.kind == MERGE and stage == "develop")

    def forecast(self, recipe: Recipe, stage: str, expect: dict) -> str:
        """How long a run in that stage takes, in words."""
        doing = {b.name for b in recipe.blocks if self._does(b, stage)}
        return recipetimes.said(*recipetimes.whole(recipe.graph, expect, doing))

    @staticmethod
    def chart(recipe: Recipe) -> dict:
        """The drawing (_flow_chart.html)."""
        suffix = {"failed": " if failed", "always": " always"}
        graph = recipe.graph
        return {"name": recipe.name, "columns": graph.columns(),
                "blocks": {b.name: {"said": b.said()} for b in recipe.blocks},
                "links": [f"{a} -> {b}{suffix.get(graph.when.get((a, b)), '')}" for a, b in graph.links]}

    async def _run_block(self, job: Job, recipe: Recipe, block: Block, stage: str, version: str, repositories: list,
                         refs: list[MachineRef], sources: dict, entry: dict, lending: str, lent: dict[str, str],
                         made: list[Path], who: Any) -> dict:
        user = who.name if who is not None else ""
        if any(r.link for r in refs):
            await self._lend(job, repositories, sources, lending, lent)
        build = build_of(recipe, block, repositories, await self.ordered(refs, user),
                         {i["name"]: i["version"] for i in job.result.get("inputs", [])})
        commits = {buildsources.repository_key(r.url): {"commit": sources[r.name]["commit"],
                                                        "branch": sources[r.name]["branch"], "from": "the recipe's run"}
                   for r in repositories}
        one = self.build_job(build, f"recipe {recipe.name}: {job.source}", kind=stage,
                             flow={"commits": commits, "version": version},
                             title=f"{recipe.name}: {block.name} {version} ({stage})")
        entry["job"] = one.id
        job.log(f"--- {block.name}: the job {one.id}")
        await flowrun.child(job, self.jobs, one, f"the recipe {recipe.name}")
        result = one.result or {}
        names = list(result.get("results") or [])
        if result.get("machine"):
            job.result["machine"] = result["machine"]
        if one.status != SUCCESS:
            return {"status": one.status, "error": one.error or "no reason given"}
        if block.files and not names:
            raise JobFailed(f"it made no {block.files}")
        if block.files:
            made += [self.folder_of(recipe, block) / n for n in names]
        return {"results": names if block.files else [], "said": f"on {result.get('machine')}"
                + (f", {', '.join(names)}" if block.files else "")}

    def _check(self, recipe: Recipe, block: Block, state: dict) -> str:
        check = check_of(block, block.name)
        folder = self.folder_of(recipe, recipe.block(check.block))
        names = [n for n in state[check.block].get("results") or [] if n.lower().endswith(".xml")]
        counts = flows.junit_counts([folder / n for n in names])
        if not counts["files"]:
            raise JobFailed(f"{check.block} made no junit xml")
        holds, read = flows.check_holds(check, counts)
        state[block.name]["read"] = read
        if not holds:
            raise JobFailed(f"{check} does not hold ({read})")
        return f"{check} holds ({read})"

    async def _copy(self, recipe: Recipe, block: Block, state: dict, stage: str, version: str, who: Any) -> list[Path]:
        found = [self.folder_of(recipe, b) / n for b in recipe.before(block, RUN)
                 for n in state[b.name].get("results") or [] if fnmatch.fnmatchcase(n, block.files or "*")]
        if not found:
            raise JobFailed(f"no file {block.files or ''} to copy".replace("  ", " "))
        folder = self.destination(block.detail, who)
        match = SPACE.fullmatch(block.detail)
        if match:
            why = await asyncio.to_thread(self.spaces.room, self.spaces.share(match.group(1)),
                                          sum(p.stat().st_size for p in found), self.spaces.root(match.group(1)))
            if why:
                raise JobFailed(why)
        naming = builds.Recipe([], [], product=recipe.product)
        return await asyncio.to_thread(buildsources.publish, found, folder,
                                       [naming.published_name(stage, version, p.name) for p in found])

    # --- what it would do ----------------------------------------------------------

    async def would(self, sub: Sub, stage: str, author: tuple[str, str], who: Any,
                    unsent: str = STOP) -> list[tuple[str, str]]:
        """[(level, text)] (objects/api.Simulation): the clones are fetched,
        and a merge is tried in a folder thrown away; nothing else changes.
        The recipes it uses are looked at the same way."""
        lines = [("stop" if unsent == STOP else "warn", f"Not pushed: {text}") for text in sub.unsent(stage)]
        if lines and unsent == STOP:
            lines.append(("later", "Push them, or choose the last build or what is pushed"))
        return lines + await self._would(sub, stage, author, who, unsent)

    async def _use_would(self, job: Job, sub: Sub, stage: str, author: tuple[str, str], who: Any,
                         unsent: str) -> list[tuple[str, str]]:
        name = sub.recipe.name
        gone = [r.name for r in sub.repositories
                if not (buildsources.mirror_path(self.builds_dir, r.url) / "HEAD").is_file()]
        if gone:
            version, why = "", f"no clone yet of {', '.join(gone)}"
        else:
            try:
                version, why = await self._stale(job, sub, stage)
            except (JobFailed, OSError) as exc:
                return [("stop", f"{name}: {exc}")]
        if unsent == LAST and (sub.pending or sub.unsent(stage)):
            return [("ok", f"{name} {version} is taken, its last build")] if version else \
                [("stop", f"{name} was never made in {stage}: there is no last build to take")]
        if not why:
            return [("ok", f"{name} {version} is taken, its last build: nothing changed since")]
        return [("ok", f"{name} is made now, {why}"),
                *((level, f"{name}, {text}") for level, text in await self._would(sub, stage, author, who, unsent))]

    async def _would(self, sub: Sub, stage: str, author: tuple[str, str], who: Any,
                     unsent: str) -> list[tuple[str, str]]:
        recipe, repositories, refs = sub.recipe, sub.repositories, sub.refs
        lines: list[tuple[str, str]] = []
        quiet = Job(id="simulation", title="", instances=[], source="")
        version = buildhistory.next_version(self.history(recipe.name), datetime.date.today().year, recipe.first_number)
        lines.append(("ok", f"Version {version}"))
        if recipe.merges(stage) and not author[1]:
            lines.append(("stop", "Its merges are signed by who runs it: a user with an email (Users page) runs it"))
        changed: list[str] = []
        for repo in repositories:
            path = buildsources.mirror_path(self.builds_dir, repo.url)
            if not (path / "HEAD").is_file():
                lines.append(("later", f"{repo.name}: OmniaCLI has no clone of it yet, the run makes it first"))
                continue
            try:
                taken = (await self._take(quiet, [repo], stage))[repo.name]
                if recipe.merges(stage):
                    taken = (await self._merge(quiet, [repo], stage, (author[0] or "nobody", author[1] or "nobody"),
                                               "simulate"))[repo.name]
            except (JobFailed, OSError) as exc:
                lines.append(("stop", str(exc)))
                continue
            if stage == "production" and recipe.merges(stage) and await buildsources.tip(path, repo.candidate) is None:
                lines.append(("warn", f"{repo.name}: no branch {repo.candidate}: nothing was ever made in test, "
                                      f"{repo.branch} is taken as it is"))
            if taken.get("to_push"):
                changed.append(repo.name)
            lines.append(("ok", f"{repo.name}: {taken['branch']} {taken['commit'][:9]}"
                          + (f", {', '.join(taken['merged'])} merged into it, no conflict" if taken.get("merged") else
                             ", nothing to merge" if recipe.merges(stage) else "")))
        lines += [("warn", f"A path of one computer: {text}") for text in absolute(recipe)]
        for name in flows.order(recipe.graph):
            block = recipe.block(name)
            if not self._does(block, stage):
                lines.append(("ok", f"{name}: not of a {stage} run"))
                continue
            said = await self._use_would(quiet, sub.uses[name], stage, author, who, unsent) if block.kind == SUB else \
                await self._block_would(recipe, block, stage, version, repositories, refs, changed, who)
            lines += [(level, f"{name}: {text}") for level, text in said]
        expect = (await asyncio.to_thread(self.times, recipe, builds.str_ref(refs[0]) if len(refs) == 1 else ""))[2]
        lines.append(("ok", f"It takes {self.forecast(recipe, stage, expect)}"
                      + (": " + ", ".join(f"{b} {duration_text(round(t.seconds))}" for b, t in expect.items()
                                          if b in recipe.graph.blocks and self._does(recipe.block(b), stage))
                         if expect else "")))
        return lines

    async def _block_would(self, recipe: Recipe, block: Block, stage: str, version: str, repositories: list,
                           refs: list[MachineRef], changed: list[str], who: Any) -> list[tuple[str, str]]:
        if block.kind == MERGE:
            return [("ok", f"new commits for {', '.join(changed)}, here only" if changed else "nothing to merge")]
        if block.kind == PUSH:
            return [("ok", f"{', '.join(changed)} pushed" if changed else "nothing to push")]
        if block.kind == TAG:
            tag = buildsources.tag_name(stage, recipe.product, version)
            return [("ok", f"{tag} on {', '.join(s.folder for s in recipe.sources)}, pushed")]
        if block.kind == CHECK:
            return [("later", f"whether {block.detail}")]
        if block.kind == APPROVE:
            ask = approve_of(block, block.name)
            return [("later", f"an admin is asked, for {ask.within} at most: {ask.question}")]
        if block.kind == COPY:
            try:
                folder = self.destination(block.detail, who)
            except JobFailed as exc:
                return [("stop", str(exc))]
            return [_folder_would(folder)]
        found = await self.balance.look(refs, who.name if who is not None else "")
        chosen = choose(found)
        if chosen is not None:
            out = [("ok", f"on {chosen.name}")]
        elif any(c.state == "busy" for c in found):
            out = [("warn", "waits for a machine: " + "; ".join(f"{c.name}: {c.why}" for c in found))]
        else:
            return [("stop", "no machine can do it: " + "; ".join(f"{c.name}: {c.why}" for c in found))]
        wants = builds.machine_variables(build_of(recipe, block, repositories, refs).recipe)
        for one in found:
            lacks = sorted(wants - (one.variables if one.variables is not None else wants))
            if lacks:
                out.append(("stop" if one is chosen or chosen is None else "warn",
                            f"{one.name} has no variable {', '.join(lacks)} (Virtual machines page, there)"))
            elif wants and one.variables is None and one.state != "out":
                out.append(("later", f"whether {one.name} has the variables {', '.join(sorted(wants))}"))
        if changed and any(r.link for r in refs):
            out.append(("ok", f"the merge of {', '.join(changed)} reaches the linked OmniaCLI on a branch deleted at "
                              "the end"))
        tools = buildsources.tools_dir(self.builds_dir)
        missing = [t for t in recipe.tools if not (tools / t).exists()]
        if missing and chosen is not None and not chosen.ref.link:
            out.append(("stop", f"no tool {', '.join(missing)} in {tools}"))
        elif recipe.tools and (chosen is None or chosen.ref.link):
            out.append(("later", f"whether the tools are there: {', '.join(recipe.tools)}"))
        out.append(("later", "whether its steps succeed"))
        return out


def _folder_would(folder: Path) -> tuple[str, str]:
    """Whether files can be written in folder, made when it is not there."""
    near = folder
    while not near.exists() and near != near.parent:
        near = near.parent
    if not near.is_dir() or not os.access(near, os.W_OK | os.X_OK):
        return "stop", f"{near} cannot be written"
    return "ok", f"into {folder}" + ("" if folder.exists() else ", made now")


def repository_of(source: Source, found: Any) -> "builds.Repository":
    """A source as builds.py has it: the line's branches of its Repository
    object (found; None: no such object)."""
    line = next((x for x in getattr(found, "lines", []) if x.name == source.line), None)
    if found is None or line is None:
        raise ConfigError(f"There is no repository {source.repository}" if found is None else
                          f"The repository {source.repository} has no line {source.line}")
    if not line.production:
        raise ConfigError(f"The line {source.line} of {source.repository} has no production branch")
    return builds.Repository(source.folder, found.url, line.production, list(line.develop), line.test)


