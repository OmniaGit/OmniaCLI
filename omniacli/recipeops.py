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

from . import buildhistory, builds, buildsources, flowrun, flows, gitcredentials, recipetimes
from .config import ConfigError
from .jobs import SUCCESS, Job, JobFailed, duration_text
from .machinebalance import choose
from .ops import capture
from .spaceops import SpaceRefused
from .virtualmachines import MachineRef

STAGES = builds.KINDS  # develop, test, production
MERGE, RUN, CHECK, APPROVE, PUSH, TAG, COPY = KINDS = ("merge", "run", "check", "approve", "push", "tag", "copy")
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
        text = {MERGE: "merge", RUN: f"run, makes {self.files}" if self.files else "run", CHECK: self.detail,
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


def build_of(recipe: Recipe, block: Block, repositories: list, refs: list[MachineRef]) -> "builds.Build":
    """The recipe of builds.py a run block is: its sources at the commits
    given, its steps, no number, tag nor publishing of its own (type test)."""
    where = f"{recipe.name}, {block.name}"

    def own(text: str) -> str:
        return with_sources(text, recipe, where)
    data = {
        "label": f"{recipe.name}, {block.name}", "type": "test",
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

    # --- a run ------------------------------------------------------------------

    async def run(self, job: Job, recipe: Recipe, stage: str, repositories: list, refs: list[MachineRef],
                  author: tuple[str, str], who: Any) -> dict:
        """The recipe made in stage: {version, commits, files}."""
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
                                   if "seconds" in s}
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
        build = build_of(recipe, block, repositories, await self.ordered(refs, user))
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

    async def would(self, recipe: Recipe, stage: str, repositories: list, refs: list[MachineRef],
                    author: tuple[str, str], who: Any) -> list[tuple[str, str]]:
        """[(level, text)] (objects/api.Simulation): the clones are fetched,
        and a merge is tried in a folder thrown away; nothing else changes."""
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
            lines += [(level, f"{name}: {text}") for level, text in
                      await self._block_would(recipe, block, stage, version, repositories, refs, changed, who)]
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


