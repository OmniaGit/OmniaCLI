# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What OmniaCLI lends to the types of object that ask for it (needs), by
name: a type never reaches into OmniaCLI by itself.

git: GitService: the clones, the credentials, the working copies of the
servers, the repositories the recipes and the flows name.
spaces: spaceops.Spaces: the shared spaces, their files and their syncs.
servers: ServerService: the servers, and what is done to them (serverops).
machines: MachineService: the virtual machines, and their jobs.
balance: machinebalance.Balance: one of several machines to do something.
uploads: UploadService: where files are published, and the recipes that do.
recipes: recipeops.Recipes: the runs of the recipes, and their versions.
objects: engine.ObjectService: the actions of the other objects, for a type
that wraps one."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .. import buildsources, builds, flows, gitcredentials
from ..config import ConfigError, Repository
from ..ops import capture
from ..jobs import JobManager

NAMES = ("git", "servers", "machines", "spaces", "balance", "uploads", "recipes", "objects")


@dataclass
class WorkingCopy:
    """A folder with a git working copy that servers of this OmniaCLI use."""

    path: Path
    name: str
    remote: str = "origin"
    url: str = ""     # its remote's, over https ("": none, why says)
    why: str = ""
    git_options: tuple = field(default=(), repr=False)
    # who uses it: (instance key, server, stage, branch it expects, whether
    # it keeps local changes, the server's parent)
    used: list["Use"] = field(default_factory=list)

    @property
    def branches(self) -> list[str]:
        return list(dict.fromkeys(u.branch for u in self.used))

    def repository(self, branch: str) -> Repository:
        return Repository(self.name, self.path, branch, self.remote, self.git_options)


@dataclass
class Use:
    key: str
    server: str
    stage: str
    branch: str
    keeps_changes: bool = False
    parent: str = ""


@dataclass
class Declared:
    """A repository a recipe or a flow names by its url."""

    where: str
    url: str
    branch: str = ""
    candidate: str = ""
    develop: list[str] = field(default_factory=list)


class GitService:
    def __init__(self, settings):
        self.settings = settings
        # {(folder, remote): (its .git/config's time, url)}
        self._urls: dict[tuple[Path, str], tuple[int, str]] = {}

    @property
    def builds_dir(self) -> Path:
        return self.settings.builds_dir

    def options(self) -> tuple:
        """The git options of the credentials OmniaCLI's own clones use."""
        try:
            return gitcredentials.builds_options(self.settings.credentials_file)
        except gitcredentials.CredentialError as exc:
            raise ConfigError(f"the git credentials: {exc}") from None

    async def remote_url(self, path: Path, remote: str = "origin") -> str:
        """The url of a working copy's remote as written ("" none)."""
        try:
            stamp = (path / ".git" / "config").stat().st_mtime_ns
        except OSError:
            stamp = 0  # no such folder, or a worktree (.git is a file)
        kept = self._urls.get((path, remote))
        if stamp and kept and kept[0] == stamp:
            return kept[1]
        if not path.is_dir():
            return ""
        code, out = await capture(["git", "config", "--get", f"remote.{remote}.url"], cwd=path, timeout=10)
        url = out.splitlines()[0].strip() if code == 0 and out else ""
        self._urls[(path, remote)] = (stamp, url)
        return url

    @staticmethod
    def https(url: str) -> str:
        """url over https, without user nor token; JobFailed when it cannot be."""
        return buildsources.submodule_url("", url)

    async def working_copies(self) -> list[WorkingCopy]:
        """Every folder the servers use, once, with who uses it."""
        found: dict[Path, WorkingCopy] = {}
        for server in self.settings.servers.values():
            for role, inst in server.instances.items():
                stage = server.stage if len(server.instances) == 1 else role
                for repo in inst.repositories:
                    copy = found.setdefault(repo.path, WorkingCopy(repo.path, repo.name, repo.remote,
                                                                   git_options=repo.git_options))
                    copy.used.append(Use(inst.key, server.name, stage, repo.branch, inst.keeps_local_changes,
                                         server.parent or ""))

        async def fill(copy: WorkingCopy) -> None:
            raw = await self.remote_url(copy.path, copy.remote)
            if not raw:
                copy.why = f"no remote {copy.remote}" if copy.path.is_dir() else "the folder does not exist"
                return
            try:
                copy.url = self.https(raw)
            except Exception as exc:  # noqa: BLE001 - said on the page
                copy.why = str(exc).replace("the submodule url", "its remote")

        await asyncio.gather(*(fill(c) for c in found.values()))
        return list(found.values())

    def declared(self) -> list[Declared]:
        """The repositories of the recipes and of the flows' blocks."""
        out = []
        for name, build in builds.load(self.settings.builds_file).items():
            for repo in (build.recipe.repositories if build.recipe is not None else []):
                out.append(Declared(f"recipe {name}", repo.url, repo.branch, repo.candidate, list(repo.dev_branches)))
        for name, flow in flows.load(self.settings.builds_file.parent / "flows.yaml").items():
            for block in flow.repository_blocks().values():
                out.append(Declared(f"flow {name}", block.url))
        return out


@dataclass
class ServerService:
    """The servers of this OmniaCLI, live, and what serverops needs."""

    settings: Any
    jobs: JobManager
    # LinkClients, Consumers
    links: Any
    consumers: Any
    # state(instance): running, stopped or unknown (async)
    state: Callable[[Any], Awaitable[str]]

    def sharing(self, instance, only: set[str] | None = None) -> dict[tuple[str, ...], list[Path]]:
        """{the other servers, live or not: the folders of the instance's
        repositories (only: those of these names) that are their code too}."""
        mine = {r.path for r in instance.repositories if only is None or r.name in only}
        users: dict[Path, set[str]] = {}
        for server in self.settings.servers.values():
            for other in server.instances.values():
                if other.key != instance.key:
                    for path in {r.path for r in other.repositories} & mine:
                        users.setdefault(path, set()).add(other.key)
        out: dict[tuple[str, ...], list[Path]] = {}
        for path in sorted(users):
            out.setdefault(tuple(sorted(users[path])), []).append(path)
        return out


@dataclass
class UploadService:
    settings: Any

    @property
    def file(self) -> Path:
        """uploads.yaml (uploads.py)."""
        return self.settings.uploads_file

    def recipes(self, name: str) -> list[tuple[str, str]]:
        """[(recipe, <destination>:<channel>)] of those that upload there."""
        return [(build.name, target) for build in builds.load(self.settings.builds_file).values()
                if build.recipe is not None for target in dict.fromkeys(build.recipe.upload.values())
                if target.partition(":")[0] == name]


@dataclass
class MachineService:
    """The virtual machines and their jobs, as the application runs them
    (app.py): one job at a time on a machine, the builds that hold one, its
    backup, its shut down when idle."""

    # all() -> {name: VirtualMachine}; HTTPException when they cannot be read
    all: Callable[[], dict]
    # row(vm): the machine as its row shows it, its state read now (async)
    row: Callable[[Any], Awaitable[dict]]
    # job(name, what, source, payload, user, wrap=...) -> Job (async)
    job: Callable[..., Awaitable[Any]]
    # would(name, what, payload, user) -> [(level, text)]: what job would do (async)
    would: Callable[..., Awaitable[list]]
    # copy(name, payload, user, source, wrap) -> Job; copy_would(...) -> [(level, text)] (async)
    copy: Callable[..., Awaitable[Any]]
    copy_would: Callable[..., Awaitable[list]]
    # the names of the linked OmniaCLIs
    links: Callable[[], list[str]]
    # who uses the machine, in words
    used_by: Callable[[str], list[str]]
    # whether its type shows its screen (screens.py)
    can_show: Callable[[Any], bool]
    # what the dialog that adds and changes them is drawn with (_machine_form.html):
    # {"types", "links", "names"}
    form: Callable[[], dict] = dict
