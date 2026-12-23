# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Builds (docs/vms.md): a program built on a build machine and then
installed on test machines, each step a job, as one build job.

A build is defined once and run whenever it is wanted. Its definition
says:

- build_on: the machines that may build it, on this OmniaCLI or on a
  linked one; the build takes the first free one;
- sync: the shared spaces (vmshares.py) its files are in, each whole or a
  folder of it (<space>/<folder>): synced with the link before and after
  each step of the script on a machine of a linked OmniaCLI;
- install_on: the machines that install what it built, here or linked (a
  linked one's do not install yet: its install is reported not run);
- script: the build itself, a program run on this OmniaCLI's host (the
  product's build script, which sends its steps to the build machine);
- output: the folder, on this host, its installers end up in;
- install: how install_on reaches and installs them (Install);
- actions: optional programs at four moments: before_build and
  after_build on this host, before_install and after_install in each
  machine that installs (a path there, as a machine's command).

A build is made in one of two ways:

- a script: the product's build script, run on this host (script, with
  sync and output), which sends its steps to the machine itself;
- a recipe: everything the build needs, said in the definition, so that
  any OmniaCLI can run it (docs/vms.md, "Recipes"):
  - repositories: the git repositories of its sources, each with its
    url and a branch for each stage: branch (production, 2026),
    candidate_branch (test, <branch>_candidate when not named) and its
    development branches (develop, 2026_dev_matteo); this OmniaCLI clones
    and pulls them with its own git credentials;
  - venv: when the code is Python, the virtualenv of this recipe in the
    machine: the base interpreter there (its full path: no %VARIABLE% is
    expanded) and the requirements files (paths in the sources) its
    libraries come from;
  - tools: what the build needs that is not in git (runtimes, SDKs): paths
    in this OmniaCLI's tools folder;
  - inputs: the results of other recipes of this OmniaCLI it builds with
    (the installer of PyComBridge inside the add-in's), each by name: the
    files the last successful build of the same stage of that recipe
    published (or of the version given), checked against its history, in
    {inputs}\\<name>, a .zip unpacked there; sent to the linked OmniaCLI
    that builds it;
  - services: servers of this OmniaCLI that must run while it builds
    (an Odoo the program connects to);
  - steps: the programs run in the machine, in order, each a path there
    with its arguments; {sources}, {work}, {output}, {tools}, {inputs},
    {venv} and {python} (the recipe's virtualenv) become their paths in the
    machine;
  - a step with desktop: true runs in the machine's desktop session, as a
    scheduled task of its account (logged in first when it is not), for
    what needs a visible desktop; its dialogs are watched (desktopstep.py);
  - env: variables added to the environment of every step, with the same
    {places} in their values;
  - results: which files of {output} it made (*.exe);
  - publish: the folder of this host its results are copied to at the end;
  - product: the name of the product (ApiCadTrayManager): with it, each
    result is copied to publish under the name its kind of build gives
    (names), not the one the build made;
  - upload: by kind of build, where its published results are uploaded,
    <destination>:<channel> (uploads.py; a kind left out is not uploaded);
  - names: by kind of build (develop, test, production), the name of a
    result in publish, with {product}, {version} (<year>.1.<n>) and {ext}
    (the result's extension, .exe, .tar.gz); a kind left out takes
    NAMES's: dev_{product}_{version}{ext}, test_{product}_{version}{ext},
    {product}{ext}.
  - first_number: the lowest n of its versions (default 1), for a product
    that already carried versions <year>.1.<n> before it was built by a
    recipe: MultyCapture had 2026.1.1-2026.1.6, so its recipe has 7.
  - type: what it does (2026-12-19): build (the default), test or install.
    A test runs its steps on the sources (no input) or on what a build
    made (its input); an install installs what a build made, on the
    machine of build_on. Neither numbers anything: it carries the
    version of the build it takes (version_of: which input, when it has
    more than one; a test of the sources only, none), tags nothing,
    merges and pushes nothing, and need not make results. Its sources
    are the commits the build it takes was made from, for a repository
    that build has too, else the branch of its stage as it is (develop:
    the newest development branch; test: the candidate branch; production:
    the branch). product, names, upload, first_number and install_on are
    for a build only.

Every run of a recipe carries a version, <year>.1.<n>, given to its steps
as OMNIA_BUILD_VERSION and kept in the recipe's history (buildhistory.py).

They are kept in their own file (builds.yaml, next to the servers):

    api:
      label: api (OmniaConfigurator3)
      build_on: [build-windows, office:build-windows]
      sync: [share/_build/api, share/Software/OmniaSolutions/api]
      install_on: [W11-IV25-SW25, office:test-sw]
      script:
        program: /media/OneTDisk/workspace/OmniaConfigurator3/Setup/release.py
        args: [test]
        timeout: 14400
      output: /home/build/share/Software/OmniaSolutions/api
      install:
        in_machine: 'Z:\\Software\\OmniaSolutions\\api'
        installers: '*.exe'
      actions:
        before_build: /usr/local/bin/notify start
        after_install: {script: 'C:\\tests\\smoke.bat', timeout: 600}

    api-tray:
      label: api tray manager
      build_on: [build-windows, office:build-windows]
      repositories:
        OmniaConfigurator3:
          url: https://git.example.com/api.git
          branch: '2026'
          dev_branches: [2026_dev_matteo]
      venv:
        python: 'C:\\Python312\\python.exe'
        requirements: [OmniaConfigurator3/requirements_client.txt]
      tools: [vc_runtime_14.44.35211_x64]
      services: [plm-build]
      steps:
        - {label: tray, script: 'C:\\Windows\\System32\\cmd.exe',
           args: ['/c', '{sources}\\OmniaConfigurator3\\Setup\\build_tray.bat'], timeout: 7200}
      results: '*.exe'
      publish: /home/build/share/Software/OmniaSolutions/api
      product: ApiCadTrayManager
      names: {test: 'candidate_{product}_{version}{ext}'}
      upload: {test: 'download-omnia:candidate', production: 'download-omnia:stable'}
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .config import SERVER_NAME, ConfigError
from .workspacehelper import REPOSITORY as REPOSITORY_NAME
from .workspaceops import BRANCH, REPOSITORY_URL
from .virtualmachines import (MAX_COMMAND_TIMEOUT, VARIABLE, Command, MachineRef, VirtualMachine, parse_args,
                              parse_command, parse_machine_ref)

BUILD_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
# the keys of a build made by a script, and of one made by a recipe
SCRIPT_KEYS = ("script", "sync", "output")
RECIPE_KEYS = ("type", "repositories", "venv", "tools", "services", "env", "steps", "results", "publish",
               "product", "names", "upload", "inputs", "version_of", "first_number")
# what a recipe does: builds a product (numbered, tagged), tests a product
# or its sources, or installs a product; a test or an install carries the
# version of the build it takes as input, and tags nothing
RECIPE_TYPES = ("build", "test", "install", "script")
# the keys only a build recipe has: they name, number and send what it makes
BUILD_ONLY_KEYS = ("product", "names", "upload", "first_number")
# the kinds of a recipe's build (buildsources.py: which commit), and the
# name each gives a result in publish when the recipe names its product
KINDS = ("develop", "test", "production")
# the branch of a test build, after the production one when the recipe names none
CANDIDATE_SUFFIX = "_candidate"
NAMES = {"develop": "dev_{product}_{version}{ext}", "test": "test_{product}_{version}{ext}",
         "production": "{product}{ext}"}
NAME_PLACES = ("product", "version", "ext")
PRODUCT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# the highest number a recipe's first build may take (first_number)
MAX_FIRST_NUMBER = 99999
# the version a recipe's input may be fixed at (buildhistory.py)
INPUT_VERSION = re.compile(r"\d{4}\.1\.\d{1,5}")
# where a kind's results are uploaded (uploads.py): <destination>:<channel>
UPLOAD_TARGET = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}:[a-z0-9][a-z0-9_-]{0,31}")
# extensions of two parts, kept whole in {ext}
DOUBLE_EXT = (".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst")
KEYS = ("label", "build_on", "install_on", "install", "actions", "kept_by", *SCRIPT_KEYS, *RECIPE_KEYS)
# what of a recipe goes to a linked OmniaCLI that builds it (linked_recipe)
LINKED_KEYS = ("label", "type", "repositories", "venv", "tools", "services", "env", "steps", "results")
# what a step's script and arguments may name: its paths in the machine
PLACES = ("sources", "work", "output", "tools", "inputs", "local", "cmd", "venv", "python", "sep")
# {machine:<name>}: a variable of the machine that does it (virtualmachines.py)
MACHINE_PLACE = "machine:"
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
PLACE = re.compile(r"\{([a-z_]+(?::[^{}]*)?)\}")
STEP_NAME = "step"
# a space of sync: its name (vmshares.SHARE_NAME), then a folder of it
SYNC_ENTRY = re.compile(r"([a-z0-9][a-z0-9_-]{0,31})(/.*)?")
# the moments of the actions: on this host, then in each installing machine
HOST_ACTIONS = ("before_build", "after_build")
MACHINE_ACTIONS = ("before_install", "after_install")
DEFAULT_BUILD_TIMEOUT = 4 * 3600
DEFAULT_ACTION_TIMEOUT = 3600
DEFAULT_INSTALL_TIMEOUT = 3600
# in install's script and args: the installer, as the machine reaches it
INSTALLER = "{installer}"
# and the name of the machine that installs
MACHINE = "{machine}"


@dataclass
class HostProgram:
    """A program run on this OmniaCLI's host: the build script, or an
    action before or after the build."""

    program: str
    args: list[str] = field(default_factory=list)
    # the folder it runs in ("": the program's own)
    cwd: str = ""
    timeout: int = DEFAULT_ACTION_TIMEOUT

    def to_dict(self, default_timeout: int) -> dict:
        out: dict = {"program": self.program}
        if self.args:
            out["args"] = list(self.args)
        if self.cwd:
            out["cwd"] = self.cwd
        if self.timeout != default_timeout:
            out["timeout"] = self.timeout
        return out


@dataclass
class Install:
    """How a machine of install_on installs what the build made: for each
    installer the build wrote in output (a file new or changed, its name
    matching installers), script with args run in the machine, {installer}
    in them replaced by the installer's path there (in_machine, the output
    folder as the machines reach it, and its name). By default the
    installer itself is run."""

    in_machine: str
    installers: str = "*"
    script: str = INSTALLER
    args: list[str] = field(default_factory=list)
    timeout: int = DEFAULT_INSTALL_TIMEOUT

    def installer_path(self, name: str) -> str:
        sep = "/" if "/" in self.in_machine and "\\" not in self.in_machine else "\\"
        return self.in_machine.rstrip("/\\") + sep + name

    def command(self, name: str, machine: str = "") -> tuple[str, list[str]]:
        """The program and its arguments for the installer name, in machine."""
        path = self.installer_path(name)

        def fill(text: str) -> str:
            return text.replace(INSTALLER, path).replace(MACHINE, machine)
        return fill(self.script), [fill(a) for a in self.args]

    def to_dict(self) -> dict:
        out: dict = {"in_machine": self.in_machine}
        if self.installers != "*":
            out["installers"] = self.installers
        if self.script != INSTALLER:
            out["script"] = self.script
        if self.args:
            out["args"] = list(self.args)
        if self.timeout != DEFAULT_INSTALL_TIMEOUT:
            out["timeout"] = self.timeout
        return out


def parse_install(value, where: str) -> Install:
    where = f"{where}, install"
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: a mapping {{in_machine, installers, script, args, timeout}} is needed")
    unknown = set(value) - {"in_machine", "installers", "script", "args", "timeout"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    in_machine = str(value.get("in_machine") or "").strip()
    if not in_machine:
        raise ConfigError(f"{where}: no in_machine (the output folder as the machines reach it)")
    installers = str(value.get("installers") or "*").strip()
    if "/" in installers or "\\" in installers:
        raise ConfigError(f"{where}: installers is a pattern of file names (*.exe), no folder")
    script = str(value.get("script") or INSTALLER).strip()
    try:
        timeout = int(DEFAULT_INSTALL_TIMEOUT if value.get("timeout") in (None, "") else value["timeout"])
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: timeout is a number of seconds") from None
    if not 1 <= timeout <= MAX_COMMAND_TIMEOUT:
        raise ConfigError(f"{where}: timeout from 1 to {MAX_COMMAND_TIMEOUT} seconds")
    return Install(in_machine=in_machine, installers=installers, script=script,
                   args=parse_args(value.get("args"), where), timeout=timeout)


@dataclass
class Repository:
    """A git repository of a recipe's sources, cloned in a folder of its
    name, with a branch for each stage (buildsources.py; the rule of
    2026-12-18): a develop build takes the newest of dev_branches, a test
    build candidate with dev_branches merged into it (and pushed), a
    production build branch with candidate merged into it (and pushed).
    candidate_branch empty: <branch>_candidate."""

    name: str
    url: str
    branch: str
    dev_branches: list[str] = field(default_factory=list)
    candidate_branch: str = ""

    @property
    def candidate(self) -> str:
        return self.candidate_branch or f"{self.branch}{CANDIDATE_SUFFIX}"

    def to_dict(self) -> dict:
        out: dict = {"url": self.url, "branch": self.branch}
        if self.candidate_branch:
            out["candidate_branch"] = self.candidate_branch
        if self.dev_branches:
            out["dev_branches"] = list(self.dev_branches)
        return out


@dataclass
class Venv:
    """The recipe's own virtualenv in the machine, for Python code: made
    with python (the base interpreter there) and filled from requirements
    (files of the sources, by their path there with /)."""

    python: str
    requirements: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        out: dict = {"python": self.python}
        if self.requirements:
            out["requirements"] = list(self.requirements)
        return out


@dataclass
class Input:
    """What a recipe takes from another recipe of this OmniaCLI: the files
    its last successful build of the same stage published (a version
    given: that build), in {inputs}\\<name> (a .zip unpacked there)."""

    name: str
    recipe: str
    version: str = ""

    def to_dict(self) -> dict:
        return {"recipe": self.recipe, **({"version": self.version} if self.version else {})}


@dataclass
class Recipe:
    """Everything a build needs, so that any OmniaCLI can run it."""

    repositories: list[Repository]
    steps: list[Command]
    # build, test or install (RECIPE_TYPES)
    type: str = "build"
    venv: Venv | None = None
    # paths in the tools folder, with /
    tools: list[str] = field(default_factory=list)
    # servers of the OmniaCLI that runs it, running while it builds
    services: list[str] = field(default_factory=list)
    # the files of {output} it made
    results: str = "*"
    # the folder of this host its results are copied to ("": none)
    publish: str = ""
    # variables added to the environment of every step, {place}s filled
    env: dict[str, str] = field(default_factory=dict)
    # the product's name: with it the results take in publish the name of
    # their kind of build (names, over NAMES); "": the names they were made with
    product: str = ""
    names: dict[str, str] = field(default_factory=dict)
    # by kind of build: <destination>:<channel> its published results go to
    upload: dict[str, str] = field(default_factory=dict)
    # the published results of other recipes it builds with
    inputs: list[Input] = field(default_factory=list)
    # the lowest n its builds take in <year>.1.<n>: above the versions a
    # product already carried before it was built by a recipe
    first_number: int = 1
    # a test or an install with more than one input: the input whose
    # version it carries
    version_of: str = ""
    # the steps (1, 2, ...) run in the machine's desktop session (desktopstep.py)
    desktop_steps: list[int] = field(default_factory=list)

    def tested_input(self) -> str:
        """The input whose build a test or an install carries the version
        of: version_of, else the only input; "" for a build, or for a test
        of the sources only (no input)."""
        if self.type == "build":
            return ""
        return self.version_of or (self.inputs[0].name if len(self.inputs) == 1 else "")

    def published_name(self, kind: str, version: str, made: str) -> str:
        """The name in publish of the result made, in a build of kind."""
        if not self.product:
            return made
        double = next((e for e in DOUBLE_EXT if made.lower().endswith(e)), "")
        ext = made[-len(double):] if double else Path(made).suffix
        return (self.names.get(kind) or NAMES[kind]).format(product=self.product, version=version, ext=ext)


@dataclass
class Build:
    name: str
    build_on: list[MachineRef]
    # made by a script (script) or by a recipe (recipe): one of the two
    script: HostProgram | None = None
    recipe: Recipe | None = None
    label: str = ""
    install_on: list[MachineRef] = field(default_factory=list)
    output: str = ""
    # how install_on installs (None: install_on is empty)
    install: Install | None = None
    # host actions by moment (HOST_ACTIONS)
    host_actions: dict[str, HostProgram] = field(default_factory=dict)
    # machine actions by moment (MACHINE_ACTIONS)
    machine_actions: dict[str, Command] = field(default_factory=dict)
    # the shared spaces synced around a step on a linked machine: (space, folder or "")
    sync: list[tuple[str, str]] = field(default_factory=list)
    # a recipe a linked OmniaCLI sent to be built here: that link's name
    # (it keeps it: changed only by it); "" one of this OmniaCLI's own
    kept_by: str = ""

    @property
    def key(self) -> str:
        """The key of its jobs: one build of it at a time."""
        return f"build/{self.name}"


def parse_host_program(value, where: str, default_timeout: int) -> HostProgram:
    """A command line, or {program, args, cwd, timeout}; the program by its
    absolute path."""
    if isinstance(value, str):
        try:
            words = shlex.split(value)
        except ValueError as exc:
            raise ConfigError(f"{where}: {exc}") from None
        if not words:
            raise ConfigError(f"{where}: no program")
        value = {"program": words[0], "args": words[1:]}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: a command line or a mapping {{program, args, cwd, timeout}} is needed")
    unknown = set(value) - {"program", "args", "cwd", "timeout"}
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    program = str(value.get("program") or "").strip()
    if not program:
        raise ConfigError(f"{where}: no program")
    if not os.path.isabs(program):
        raise ConfigError(f"{where}: the program by its absolute path")
    cwd = str(value.get("cwd") or "").strip()
    if cwd and not os.path.isabs(cwd):
        raise ConfigError(f"{where}: cwd is an absolute path")
    try:
        timeout = int(default_timeout if value.get("timeout") in (None, "") else value["timeout"])
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: timeout is a number of seconds") from None
    if not 1 <= timeout <= MAX_COMMAND_TIMEOUT:
        raise ConfigError(f"{where}: timeout from 1 to {MAX_COMMAND_TIMEOUT} seconds")
    return HostProgram(program=program, args=parse_args(value.get("args"), where), cwd=cwd, timeout=timeout)


def _refs(value, where: str, what: str, needed: bool) -> list[MachineRef]:
    if value in (None, "", []):
        if needed:
            raise ConfigError(f"{where}: {what} names no machine")
        return []
    if isinstance(value, (str, dict)):
        value = [value]
    if not isinstance(value, list):
        raise ConfigError(f"{where}: {what} is a list of machines")
    refs = [parse_machine_ref(v, f"{where}, {what}") for v in value]
    seen = set()
    for ref in refs:
        if (ref.link, ref.vm) in seen:
            raise ConfigError(f"{where}: {what} names {ref} twice")
        seen.add((ref.link, ref.vm))
    return refs


def parse_sync(value, where: str) -> list[tuple[str, str]]:
    """<space> or <space>/<folder>: (space, folder)."""
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ConfigError(f"{where}: sync is a list of shared spaces (<space> or <space>/<folder>)")
    found = []
    for entry in value:
        match = SYNC_ENTRY.fullmatch(str(entry).strip().strip("/"))
        if match is None:
            raise ConfigError(f"{where}: sync {entry!r}: a shared space's name, then a folder of it")
        folder = (match.group(2) or "").strip("/")
        if any(part in ("", ".", "..") for part in folder.split("/")) and folder:
            raise ConfigError(f"{where}: sync {entry!r}: a folder inside the space")
        if (match.group(1), folder) not in found:
            found.append((match.group(1), folder))
    return found


def _names(value, where: str, what: str) -> list:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ConfigError(f"{where}: {what} is a list")
    return [str(v).strip() for v in value]


def _relative(path: str, where: str) -> str:
    """A path inside a folder, with /: no absolute path, no .. ."""
    parts = path.replace("\\", "/").strip("/").split("/")
    if not path or path.startswith(("/", "\\")) or re.match(r"[A-Za-z]:", path) \
            or any(p in ("", ".", "..") for p in parts):
        raise ConfigError(f"{where}: {path!r} is a path inside the folder, with /")
    return "/".join(parts)


def parse_repositories(value, where: str) -> list[Repository]:
    where = f"{where}, repositories"
    if not isinstance(value, dict) or not value:
        raise ConfigError(f"{where}: a mapping of repositories by name {{url, branch, candidate_branch, "
                          "dev_branches}} is needed")
    found = []
    for name, data in value.items():
        name = str(name)
        here = f"{where}, {name}"
        if not REPOSITORY_NAME.fullmatch(name):
            raise ConfigError(f"{here}: a repository's name is letters, digits and . _ - , at most 64")
        if not isinstance(data, dict):
            raise ConfigError(f"{here}: a mapping {{url, branch, candidate_branch, dev_branches}} is needed")
        unknown = set(data) - {"url", "branch", "candidate_branch", "dev_branches"}
        if unknown:
            raise ConfigError(f"{here}: no key {', '.join(sorted(unknown))}")
        url = str(data.get("url") or "").strip()
        if not REPOSITORY_URL.fullmatch(url) or ".." in url:
            raise ConfigError(f"{here}: {url!r} is not an https:// address of a repository (no user or token "
                              "in it: those are the git credentials of OmniaCLI)")
        branch = str(data.get("branch") or "").strip()
        candidate = str(data.get("candidate_branch") or "").strip()
        dev = _names(data.get("dev_branches"), here, "dev_branches")
        for one in [branch, *([candidate] if candidate else []), *dev]:
            if not BRANCH.fullmatch(one) or one.startswith(("-", "/")) or ".." in one:
                raise ConfigError(f"{here}: {one!r} is not a branch name")
        repo = Repository(name=name, url=url, branch=branch, dev_branches=dev,
                          candidate_branch="" if candidate == f"{branch}{CANDIDATE_SUFFIX}" else candidate)
        named = [repo.branch, repo.candidate, *repo.dev_branches]
        if len(set(named)) != len(named):
            raise ConfigError(f"{here}: a branch named twice (production {repo.branch}, test {repo.candidate}, "
                              f"develop {', '.join(repo.dev_branches) or 'none'})")
        found.append(repo)
    return found


def fill(text: str, places: dict[str, str]) -> str:
    """A step's program or argument with its {place}s replaced by their paths."""
    return PLACE.sub(lambda m: places.get(m.group(1), m.group(0)), text)


def check_places(text: str, where: str, python: bool) -> None:
    """The {place}s a step names: its paths in the machine."""
    for place in PLACE.findall(text):
        if place.startswith(MACHINE_PLACE):
            if not VARIABLE.fullmatch(place[len(MACHINE_PLACE):]):
                raise ConfigError(f"{where}: {{{place}}} names no variable of a machine")
        elif place not in PLACES:
            raise ConfigError(f"{where}: no place {{{place}}} (they are {', '.join('{' + p + '}' for p in PLACES)})")
        if place in ("python", "venv") and not python:
            raise ConfigError(f"{where}: {{{place}}} with no venv")


def machine_variables(recipe: "Recipe") -> set[str]:
    """The variables of the machine the recipe names: {machine:<name>}."""
    texts = [recipe.venv.python if recipe.venv is not None else "", *recipe.env.values(),
             *(text for step in recipe.steps for text in (step.script, *step.args))]
    return {place[len(MACHINE_PLACE):] for text in texts for place in PLACE.findall(text)
            if place.startswith(MACHINE_PLACE)}


def parse_recipe(data: dict, where: str) -> Recipe:
    recipe_type = str(data.get("type") or "build").strip()
    if recipe_type not in RECIPE_TYPES:
        raise ConfigError(f"{where}: type is {', '.join(RECIPE_TYPES)}")
    if recipe_type == "build" and data.get("repositories") in (None, "", {}):
        raise ConfigError(f"{where}: a recipe needs repositories (its sources)")
    if recipe_type == "script" and data.get("repositories") not in (None, "", {}):
        raise ConfigError(f"{where}: a script recipe names no repository: its scripts are tools ({{tools}}) "
                          "of the OmniaCLI it runs on; a test takes sources")
    if recipe_type != "build":
        given = [k for k in BUILD_ONLY_KEYS if data.get(k) not in (None, "", {}, [])
                 and not (k == "first_number" and str(data[k]).strip() == "1")]
        if given:
            raise ConfigError(f"{where}: a {recipe_type} recipe carries the version of the build it takes and names "
                              f"nothing: {', '.join(given)} only for a build recipe")
    repositories = parse_repositories(data["repositories"], where) \
        if data.get("repositories") not in (None, "", {}) else []
    venv = None
    if data.get("venv") not in (None, "", {}):
        value = data["venv"]
        if not isinstance(value, dict):
            raise ConfigError(f"{where}, venv: a mapping {{python, requirements}} is needed")
        unknown = set(value) - {"python", "requirements"}
        if unknown:
            raise ConfigError(f"{where}, venv: no key {', '.join(sorted(unknown))}")
        python = str(value.get("python") or "").strip()
        if not python:
            raise ConfigError(f"{where}, venv: no python (the base interpreter in the machine)")
        check_places(python, f"{where}, venv", False)
        requirements = [_relative(r, f"{where}, venv, requirements")
                        for r in _names(value.get("requirements"), where, "requirements")]
        names = {r.name for r in repositories}
        for req in requirements:
            if req.split("/")[0] not in names:
                raise ConfigError(f"{where}, venv: {req} is not in a repository of the recipe "
                                  "(its path starts with the repository's name)")
        venv = Venv(python=python, requirements=requirements)
    steps_data = data.get("steps")
    if steps_data in (None, "", []):
        raise ConfigError(f"{where}: a recipe needs steps (what runs in the machine)")
    if not isinstance(steps_data, list):
        raise ConfigError(f"{where}: steps is a list of programs run in the machine, in order")
    steps, desktop = [], []
    for n, entry in enumerate(steps_data, 1):
        if isinstance(entry, dict) and "desktop" in entry:
            entry = dict(entry)
            value = entry.pop("desktop")
            if not isinstance(value, bool):
                raise ConfigError(f"{where}, step {n}: desktop is true or false")
            if value:
                desktop.append(n)
        step = parse_command(STEP_NAME, entry, f"{where}, step {n}")
        for text in (step.script, *step.args):
            check_places(text, f"{where}, step {n}", venv is not None)
        steps.append(step)
    env = data.get("env") or {}
    if not isinstance(env, dict):
        raise ConfigError(f"{where}: env is a mapping of variables")
    for key, value in env.items():
        if not ENV_NAME.fullmatch(str(key)) or not isinstance(value, (str, int, float)):
            raise ConfigError(f"{where}: env {key!r}: a variable's name, and its value")
        check_places(str(value), f"{where}, env {key}", venv is not None)
    env = {str(k): str(v) for k, v in env.items()}
    tools = [_relative(t, f"{where}, tools") for t in _names(data.get("tools"), where, "tools")]
    services = _names(data.get("services"), where, "services")
    for service in services:
        if not SERVER_NAME.fullmatch(service) or len(service) > 64:
            raise ConfigError(f"{where}: services {service!r} is not a server's name")
    results = str(data.get("results") or "*").strip()
    if "/" in results or "\\" in results:
        raise ConfigError(f"{where}: results is a pattern of file names (*.exe), no folder")
    publish = str(data.get("publish") or "").strip()
    if publish and not os.path.isabs(publish):
        raise ConfigError(f"{where}: publish is an absolute path")
    product = str(data.get("product") or "").strip()
    if product and not PRODUCT.fullmatch(product):
        raise ConfigError(f"{where}: product is a name of letters, digits, . _ - (ApiCadTrayManager)")
    names_data = data.get("names") or {}
    if not isinstance(names_data, dict):
        raise ConfigError(f"{where}: names is a mapping of kind of build ({', '.join(KINDS)}) to file name")
    unknown = set(names_data) - set(KINDS)
    if unknown:
        raise ConfigError(f"{where}, names: no kind of build {', '.join(sorted(map(str, unknown)))} "
                          f"({', '.join(KINDS)})")
    names = {}
    for kind in KINDS:
        pattern = str(names_data.get(kind) or "").strip()
        if not pattern or pattern == NAMES[kind]:
            continue
        here = f"{where}, names, {kind}"
        if "/" in pattern or "\\" in pattern or pattern in (".", ".."):
            raise ConfigError(f"{here}: a file name, no folder")
        leftover = re.sub(r"\{(product|version|ext)\}", "", pattern)
        if "{" in leftover or "}" in leftover:
            raise ConfigError(f"{here}: only {', '.join('{' + p + '}' for p in NAME_PLACES)} are filled in")
        names[kind] = pattern
    if names and not product:
        raise ConfigError(f"{where}: names needs product (the name of the product)")
    if product and not publish:
        raise ConfigError(f"{where}: product names the results in publish: publish is needed")
    upload_data = data.get("upload") or {}
    if not isinstance(upload_data, dict):
        raise ConfigError(f"{where}: upload is a mapping of kind of build to <destination>:<channel>")
    unknown = set(upload_data) - set(KINDS)
    if unknown:
        raise ConfigError(f"{where}, upload: no kind of build {', '.join(sorted(map(str, unknown)))} "
                          f"({', '.join(KINDS)})")
    upload = {}
    for kind in KINDS:
        target = str(upload_data.get(kind) or "").strip()
        if not target:
            continue
        if not UPLOAD_TARGET.fullmatch(target):
            raise ConfigError(f"{where}, upload, {kind}: <destination>:<channel> (download-omnia:candidate)")
        upload[kind] = target
    if upload and not publish:
        raise ConfigError(f"{where}: upload sends the results published: publish is needed")
    first = data.get("first_number", 1)
    if first in (None, ""):
        first = 1
    if isinstance(first, bool) or not isinstance(first, (int, str)) or not str(first).strip().isdigit() \
            or not 1 <= int(first) <= MAX_FIRST_NUMBER:
        raise ConfigError(f"{where}: first_number is a whole number from 1 to {MAX_FIRST_NUMBER}")
    inputs = parse_inputs(data.get("inputs"), where)
    version_of = str(data.get("version_of") or "").strip()
    if version_of and recipe_type == "build":
        raise ConfigError(f"{where}: version_of is for a test or an install recipe (a build has its own version)")
    if version_of and version_of not in {i.name for i in inputs}:
        raise ConfigError(f"{where}: version_of {version_of!r} is not one of its inputs")
    if recipe_type != "build" and len(inputs) > 1 and not version_of:
        raise ConfigError(f"{where}: with more than one input, version_of names the one whose version "
                          f"the {recipe_type} carries")
    return Recipe(repositories=repositories, steps=steps, type=recipe_type, venv=venv, tools=list(dict.fromkeys(tools)),
                  services=list(dict.fromkeys(services)), results=results, publish=publish, env=env,
                  product=product, names=names, upload=upload, inputs=inputs,
                  first_number=int(first), version_of=version_of, desktop_steps=desktop)


def parse_inputs(value, where: str) -> list[Input]:
    """inputs: {name: {recipe, version}} (or {name: recipe})."""
    where = f"{where}, inputs"
    if value in (None, "", {}):
        return []
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: a mapping of inputs by name {{recipe, version}} is needed")
    found = []
    for name, data in value.items():
        name, here = str(name), f"{where}, {name}"
        if not REPOSITORY_NAME.fullmatch(name):
            raise ConfigError(f"{here}: an input's name is letters, digits and . _ - , at most 64")
        if isinstance(data, str):
            data = {"recipe": data}
        if not isinstance(data, dict):
            raise ConfigError(f"{here}: a mapping {{recipe, version}} is needed")
        unknown = set(data) - {"recipe", "version"}
        if unknown:
            raise ConfigError(f"{here}: no key {', '.join(sorted(unknown))}")
        recipe = str(data.get("recipe") or "").strip()
        if not BUILD_NAME.fullmatch(recipe):
            raise ConfigError(f"{here}: recipe is the name of a recipe of this OmniaCLI")
        version = str(data.get("version") or "").strip()
        if version and not INPUT_VERSION.fullmatch(version):
            raise ConfigError(f"{here}: version is <year>.1.<n>, or left out for the last build")
        found.append(Input(name=name, recipe=recipe, version=version))
    return found


def parse_build(name: str, data) -> Build:
    where = f"build {name}"
    if not BUILD_NAME.fullmatch(name or ""):
        raise ConfigError(f"{where}: a build's name is letters, digits and . _ - , at most 64")
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a mapping is needed")
    unknown = set(data) - set(KEYS)
    if unknown:
        raise ConfigError(f"{where}: no key {', '.join(sorted(unknown))}")
    given = {k for k in KEYS if data.get(k) not in (None, "", [], {})}
    script_keys, recipe_keys = given & set(SCRIPT_KEYS), given & set(RECIPE_KEYS)
    if script_keys and recipe_keys:
        raise ConfigError(f"{where}: made by a script ({', '.join(sorted(script_keys))}) or by a recipe "
                          f"({', '.join(sorted(recipe_keys))}), not both")
    script, recipe = None, None
    if recipe_keys:
        recipe = parse_recipe(data, where)
        if any(i.recipe == name for i in recipe.inputs):
            raise ConfigError(f"{where}, inputs: a recipe does not take its own results")
    elif data.get("script") in (None, ""):
        raise ConfigError(f"{where}: no script, and no recipe (repositories and steps)")
    else:
        script = parse_host_program(data["script"], f"{where}, script", DEFAULT_BUILD_TIMEOUT)
    output = str(data.get("output") or "").strip()
    if output and not os.path.isabs(output):
        raise ConfigError(f"{where}: output is an absolute path")
    actions = data.get("actions") or {}
    if not isinstance(actions, dict):
        raise ConfigError(f"{where}: actions is a mapping of moments")
    unknown = set(actions) - set(HOST_ACTIONS) - set(MACHINE_ACTIONS)
    if unknown:
        raise ConfigError(f"{where}: no moment {', '.join(sorted(unknown))} "
                          f"(they are {', '.join(HOST_ACTIONS + MACHINE_ACTIONS)})")
    host_actions = {m: parse_host_program(actions[m], f"{where}, {m}", DEFAULT_ACTION_TIMEOUT)
                    for m in HOST_ACTIONS if actions.get(m) not in (None, "")}
    machine_actions = {m: parse_command(m.replace("_", "-"), actions[m], where)
                       for m in MACHINE_ACTIONS if actions.get(m) not in (None, "")}
    install_on = _refs(data.get("install_on"), where, "install_on", needed=False)
    if install_on and recipe is not None and recipe.type != "build":
        raise ConfigError(f"{where}: install_on is for a build recipe (an install recipe installs on build_on)")
    if machine_actions and not install_on:
        raise ConfigError(f"{where}: {', '.join(machine_actions)} with no machine in install_on")
    install = None
    if data.get("install") not in (None, "", {}):
        install = parse_install(data["install"], where)
    if install_on and recipe is not None and (install is None or not recipe.publish):
        raise ConfigError(f"{where}: install_on needs publish (the folder its results are copied to, "
                          "where the machines take them) and install (how the machines reach and install them)")
    if install_on and recipe is None and (install is None or not output):
        raise ConfigError(f"{where}: install_on needs output (where the build puts its installers) "
                          "and install (how the machines reach and install them)")
    if install is not None and not install_on:
        raise ConfigError(f"{where}: install with no machine in install_on")
    kept_by = str(data.get("kept_by") or "").strip()
    if kept_by and recipe is None:
        raise ConfigError(f"{where}: kept_by is for a recipe a linked OmniaCLI sent")
    if kept_by and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", kept_by):
        raise ConfigError(f"{where}: kept_by is a link's name")
    return Build(name=name, label=str(data.get("label") or "").strip()[:200], kept_by=kept_by,
                 build_on=_refs(data.get("build_on"), where, "build_on", needed=True),
                 install_on=install_on, script=script, recipe=recipe, output=output, install=install,
                 host_actions=host_actions, machine_actions=machine_actions,
                 sync=parse_sync(data.get("sync"), where))


def check_machines(builds: dict[str, Build], vms: dict[str, VirtualMachine], links: set[str]) -> list[str]:
    """What is wrong in the machines the builds name: one missing here, a
    link that does not exist, a machine of the other role (what a machine
    on a link is, only that OmniaCLI knows)."""
    problems = []
    for build in builds.values():
        # a test or an install runs on a test machine, or on a build machine
        # (a test of the sources)
        runs_on = ("build", "test") if build.recipe is not None and build.recipe.type != "build" else ("build",)
        for what, refs, roles in (("build_on", build.build_on, runs_on), ("install_on", build.install_on, ("test",))):
            for ref in refs:
                if ref.link:
                    if ref.link not in links:
                        problems.append(f"{build.name}: {what} {ref}: no link {ref.link}")
                elif ref.vm not in vms:
                    problems.append(f"{build.name}: {what} {ref}: no machine of this OmniaCLI")
                elif vms[ref.vm].role and vms[ref.vm].role not in roles:
                    problems.append(f"{build.name}: {what} {ref}: a {vms[ref.vm].role} machine")
    return problems


def to_dict(build: Build) -> dict:
    out: dict = {}
    if build.label:
        out["label"] = build.label
    if build.kept_by:
        out["kept_by"] = build.kept_by
    out["build_on"] = [str_ref(r) for r in build.build_on]
    if build.sync:
        out["sync"] = [f"{space}/{folder}" if folder else space for space, folder in build.sync]
    if build.install_on:
        out["install_on"] = [str_ref(r) for r in build.install_on]
    if build.script is not None:
        out["script"] = build.script.to_dict(DEFAULT_BUILD_TIMEOUT)
    if build.recipe is not None:
        recipe = build.recipe
        if recipe.type != "build":
            out["type"] = recipe.type
        if recipe.repositories:
            out["repositories"] = {r.name: r.to_dict() for r in recipe.repositories}
        if recipe.venv is not None:
            out["venv"] = recipe.venv.to_dict()
        if recipe.tools:
            out["tools"] = list(recipe.tools)
        if recipe.services:
            out["services"] = list(recipe.services)
        if recipe.env:
            out["env"] = dict(recipe.env)
        out["steps"] = [{**step.to_dict(), **({"desktop": True} if n in recipe.desktop_steps else {})}
                        for n, step in enumerate(recipe.steps, 1)]
        if recipe.results != "*":
            out["results"] = recipe.results
        if recipe.publish:
            out["publish"] = recipe.publish
        if recipe.product:
            out["product"] = recipe.product
        if recipe.names:
            out["names"] = dict(recipe.names)
        if recipe.upload:
            out["upload"] = dict(recipe.upload)
        if recipe.inputs:
            out["inputs"] = {i.name: i.to_dict() for i in recipe.inputs}
        if recipe.version_of:
            out["version_of"] = recipe.version_of
        if recipe.first_number != 1:
            out["first_number"] = recipe.first_number
    if build.output:
        out["output"] = build.output
    if build.install is not None:
        out["install"] = build.install.to_dict()
    actions: dict = {m: build.host_actions[m].to_dict(DEFAULT_ACTION_TIMEOUT)
                     for m in HOST_ACTIONS if m in build.host_actions}
    actions.update({m: build.machine_actions[m].to_dict() for m in MACHINE_ACTIONS if m in build.machine_actions})
    if actions:
        out["actions"] = actions
    return out


def linked_recipe(build: Build, vm: str) -> dict:
    """What a linked OmniaCLI gets of a recipe to build it on its machine vm:
    the recipe without what stays here (publish, install, actions)."""
    data = to_dict(build)
    return {**{k: data[k] for k in LINKED_KEYS if k in data}, "build_on": [vm]}


def hosts(build: Build) -> list[str]:
    """The hosts of a recipe's repositories (their credentials)."""
    if build.recipe is None:
        return []
    return sorted({urlsplit(r.url).netloc.lower() for r in build.recipe.repositories} - {""})


def str_ref(ref: MachineRef) -> str:
    """As the file writes it: <machine> or <link>:<machine>."""
    return f"{ref.link}:{ref.vm}" if ref.link else ref.vm


def load(path: Path) -> dict[str, Build]:
    """The builds of the file; no file, none."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: a mapping of builds is needed")
    return {str(name): parse_build(str(name), value) for name, value in data.items()}


def save(path: Path, builds: dict[str, Build]) -> None:
    """Written atomically, sorted by name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {name: to_dict(builds[name]) for name in sorted(builds, key=str.lower)}
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    os.replace(tmp, path)
