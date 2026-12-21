# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Repository: a git repository, written once.

- **url**: https; the clone OmniaCLI keeps of it is the builds' own
  (buildsources: one per url, <builds_dir>/git/<host>/<path>.git), made the
  first time an action needs it. Merges, tags and pushes are made there,
  never in someone's working copy.
- **lines**: the versions it lives in (2026, 18.0, 19.0), each with the
  branch of every stage: production, test, develop (more than one).
- **working copies**: the folders the servers use (read from the servers),
  and those added by hand: their status, pull, commit, push, branch.

A merge stays in OmniaCLI's clone until a push sends it, so tests may run
between the two: the commit waits in the type's folder (pending). Every push
is a plain one: git refuses it when the branch moved there."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ... import buildsources
from ...workspaceops import BRANCH, REPOSITORY_URL
from ..api import (COMMIT, OBJECT_API, ON_PART, TEXT, Action, ConfigError, Context, Field, Found, JobFailed, ObjectType,
                   Part, Port, Table, View)
from . import clone, copies
from .known import propose

LINE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
STAGES = ("production", "test", "develop")


@dataclass
class Line:
    name: str
    production: str = ""
    test: str = ""
    develop: list[str] = field(default_factory=list)

    def branches(self) -> list[tuple[str, str]]:
        """[(stage, branch)], production first."""
        return [(s, b) for s, b in (("production", self.production), ("test", self.test)) if b] \
            + [("develop", b) for b in self.develop]


@dataclass
class GitRepository:
    name: str
    url: str
    lines: list[Line] = field(default_factory=list)
    # the working copies added by hand (the servers' are read from them)
    folders: list[Path] = field(default_factory=list)

    @property
    def key(self) -> str:
        return buildsources.repository_key(self.url)

    def branches(self) -> list[str]:
        return list(dict.fromkeys(b for line in self.lines for _, b in line.branches()))

    def stage_of(self, branch: str) -> str:
        """The stage of a branch in the lines ("" in none; the highest when
        it is in more than one)."""
        found = {s for line in self.lines for s, b in line.branches() if b == branch}
        return next((s for s in STAGES if s in found), "")

    def role_of(self, branch: str) -> str:
        """Who may push to a branch: a develop one a developer, any other an admin."""
        return "developer" if self.stage_of(branch) == "develop" else "admin"


def check_branch(branch: str, where: str) -> str:
    branch = branch.strip()
    if not BRANCH.fullmatch(branch) or branch.startswith(("-", "/")) or ".." in branch \
            or branch.endswith(("/", ".", ".lock")) or "//" in branch:
        raise ConfigError(f"{where}: {branch!r} is not a branch name")
    return branch


def _rows(data: dict, key: str, where: str) -> list[dict]:
    rows = data.get(key) or []
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ConfigError(f"{where}: {key} is a list of rows")
    # a row left empty in the form is none
    return [r for r in rows if any(r.values())]


class RepositoryType(ObjectType):
    name = "repository"
    label = "Repository"
    plural = "Repositories"
    api_version = OBJECT_API
    needs = ("git",)
    about = ("The git repositories, each written once: its branches by stage, the clone OmniaCLI merges, tags and "
             "pushes from, and the working copies the servers use.")

    def fields(self) -> list:
        return [
            Field("url", "Address", required=True, placeholder="https://github.com/owner/repository.git",
                  help="https, without user nor token: the git credentials have those"),
            Table("lines", "Lines", (
                Field("name", "Line", required=True, placeholder="2026, 18.0"),
                Field("production", "Production", placeholder="2026"),
                Field("test", "Test", placeholder="2026_candidate"),
                Field("develop", "Develop", placeholder="2026_dev_name, …"),
            ), "A version the repository lives in, with the branch of each stage; more develop branches with a comma."),
            Table("folders", "Other working copies", (
                Field("path", "Folder", kind="path", required=True, placeholder="/home/name/workspace/repository"),
            ), "Folders of this machine OmniaCLI looks at besides the servers' ones, which it finds by itself."),
        ]

    def parse(self, name: str, data: dict) -> GitRepository:
        url = str(data.get("url") or "").strip()
        if not REPOSITORY_URL.fullmatch(url) or ".." in url:
            raise ConfigError(f"{name}: {url!r} is not an https:// address of a repository (no user or token in it)")
        lines, names, seen = [], set(), {}
        for row in _rows(data, "lines", name):
            line = str(row.get("name") or "").strip()
            if not LINE.fullmatch(line) or line in names:
                raise ConfigError(f"{name}: the line {line!r} is not a name of its own (letters, digits, . _ -)")
            names.add(line)
            where = f"{name}, line {line}"
            develop = row.get("develop") or []
            develop = develop.split(",") if isinstance(develop, str) else develop
            made = Line(line, *(check_branch(str(row[s]), where) if row.get(s) else "" for s in ("production", "test")),
                        [check_branch(str(b), where) for b in develop if str(b).strip()])
            if not made.branches():
                raise ConfigError(f"{where}: no branch")
            for stage, branch in made.branches():
                if branch in seen:
                    raise ConfigError(f"{where}: the branch {branch} is already {seen[branch]}")
                seen[branch] = f"the {stage} of {line}"
            lines.append(made)
        folders = []
        for row in _rows(data, "folders", name):
            path = Path(str(row.get("path") or "").strip())
            if not path.is_absolute() or ".." in path.parts:
                raise ConfigError(f"{name}: {str(path)!r} is not the full path of a folder")
            if path not in folders:
                folders.append(path)
        return GitRepository(name, url, lines, folders)

    def to_dict(self, repo: GitRepository) -> dict:
        out: dict = {"url": repo.url}
        if repo.lines:
            out["lines"] = [{"name": x.name, **{s: getattr(x, s) for s in STAGES if getattr(x, s)}} for x in repo.lines]
        if repo.folders:
            out["folders"] = [{"path": str(p)} for p in repo.folders]
        return out

    def summary(self, repo: GitRepository) -> str:
        return ", ".join(x.name for x in repo.lines)

    async def conflict(self, ctx: Context, repo: GitRepository, others: dict) -> str:
        same = next((n for n, o in others.items() if o.key == repo.key), "")
        return f"{same} is this repository already ({repo.url})" if same else ""

    async def used_by(self, ctx: Context, repo: GitRepository) -> list[str]:
        git = ctx.services["git"]
        used = [d.where for d in git.declared() if buildsources.repository_key(d.url) == repo.key]
        used += [f"server {u.server}" for c in await git.working_copies()
                 if c.url and buildsources.repository_key(c.url) == repo.key for u in c.used]
        return list(dict.fromkeys(used))

    async def found(self, ctx: Context, present: dict) -> tuple[list[Found], list[str]]:
        git = ctx.services["git"]
        return propose(git.declared(), await git.working_copies(), present)

    async def describe(self, ctx: Context, repo: GitRepository) -> View:
        view = View(parts_title="Working copies")
        view.facts.append(("Address", repo.url))
        await clone.describe(ctx, repo, view)
        for copy in await copies.of(ctx, repo):
            part = Part(str(copy.path), str(copy.path))
            await copies.describe(repo, copy, part)
            view.parts.append(part)
        return view

    def actions(self) -> list[Action]:
        commit = Port("commit", COMMIT, "Commit")
        return [
            Action("fetch", "Fetch", clone.fetch, clone.fetch_would, role="developer",
                   tooltip="OmniaCLI's own clone brought up to date (made the first time)"),
            Action("compare", "Compare", clone.compare, clone.compare_would, role="user", params=clone.compare_params,
                   outputs=(Port("differences", TEXT, "Differences"),),
                   tooltip="The commits a branch has and another has not"),
            Action("take", "Take", clone.take, clone.take_would, role="developer", params=clone.branch_params,
                   outputs=(commit,), button=False),
            Action("merge", "Merge", clone.merge, clone.merge_would, params=clone.merge_params, signed=True,
                   outputs=(commit,), tooltip="In OmniaCLI's clone: nothing is sent until a push"),
            Action("push", "Push", clone.push, clone.push_would, role="developer", role_for=clone.push_role,
                   params=clone.push_params, inputs=(Port("commit", COMMIT, "Commit"),), outputs=(commit,),
                   tooltip="A merge made here sent to its branch"),
            Action("branch", "New branch", clone.branch, clone.branch_would, params=clone.new_branch_params,
                   outputs=(commit,)),
            Action("tag", "Tag", clone.tag, clone.tag_would, params=clone.tag_params, signed=True,
                   inputs=(Port("commit", COMMIT, "Commit"),), outputs=(Port("tag", TEXT, "Tag"),)),
            Action("pull", "Pull", copies.pull, copies.pull_would, role="developer", on=ON_PART, alone=False,
                   locks=copies.locks, outputs=(commit,)),
            Action("commit", "Commit", copies.commit, copies.commit_would, role="developer", on=ON_PART, alone=False,
                   locks=copies.locks, params=copies.commit_params, signed=True, outputs=(commit,)),
            Action("push-copy", "Push", copies.push, copies.push_would, role="developer", role_for=copies.push_role,
                   on=ON_PART, alone=False, locks=copies.locks, outputs=(commit,),
                   tooltip="The commits of this folder sent to its branch"),
            Action("switch", "Change branch", copies.switch, copies.switch_would, on=ON_PART, alone=False,
                   locks=copies.locks, params=copies.switch_params, outputs=(commit,)),
        ]


__all__ = ["GitRepository", "JobFailed", "Line", "RepositoryType"]
