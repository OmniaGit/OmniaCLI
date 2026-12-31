# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Load and validate the OmniaCLI YAML configuration."""

from __future__ import annotations

import base64
import dataclasses
import datetime
import hashlib
import ipaddress
import os
import re
import shutil
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from croniter import croniter

from .auth import ROLES as ACCESS_ROLES
from .auth import WORKSPACE_ROLE
from . import listgroups

ROLES = ("production", "test")
# the roles a user may have on the machine: the access roles, or none but
# those of its workspaces
USER_ROLES = (*ACCESS_ROLES, WORKSPACE_ROLE)
# an MCP token saved without a role, as before tokens had one: what such a
# token could do then (read, update_test, backup_test, download backups)
TOKEN_DEFAULT_ROLE = "developer"
# process: OmniaCLI starts the service itself (odoo-bin...), its output going
# to a log of its own; compose: a Docker Compose project, the service being
# its folder (only for a plugin that runs in one: has_compose)
RESTART_TYPES = ("systemd", "initd", "process", "compose")
# the omniacli command of this venv: a compose project's commands go
# through its root helper, compose-helper (composehelper.py)
OMNIACLI_COMMAND = Path(sys.executable).parent / "omniacli"
# a server name is part of URLs and of the job keys
SERVER_STATUSES = ("active", "draft")
# what a server is for (docs/environments.md): a production, or a test or a
# develop server, each made of a production (its parent) as Odoo.sh does,
# or a demo server, whose database OmniaCLI makes again from nothing at the
# times of its cron (DemoSettings; no parent). A production's instance is
# its role production; a test's, a develop's and a demo's is its role test:
# the role says how it is guarded, the stage what it is for
STAGES = ("production", "test", "develop", "demo")
# a module's technical name, and a language as Odoo's --load-language takes it
MODULE_NAME = re.compile(r"[A-Za-z0-9_]+")
LANGUAGE = re.compile(r"[a-z]{2,3}(?:_[A-Z]{2})?(?:@[a-z]+)?")
SERVER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# the system user an instance's venv commands run as (sudo -u)
USER_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*\$?")


# the kinds of machine: on a development machine nothing is restricted, on a
# server nobody gets a shell of OmniaCLI's own user (parse_machine)
MACHINE_SERVER = "server"
MACHINE_DEVELOPMENT = "development"
MACHINE_KINDS = (MACHINE_SERVER, MACHINE_DEVELOPMENT)


class ConfigError(Exception):
    pass


@dataclass
class Repository:
    name: str
    path: Path
    branch: str
    remote: str = "origin"
    # the -c options of the server's git credentials (gitcredentials.bind),
    # given to every git command on it; not saved
    git_options: tuple = field(default=(), compare=False, repr=False)

    def git(self, *args: str) -> list[str]:
        """A git command on this repository, with its server's credentials."""
        return ["git", *self.git_options, *args]


@dataclass
class Restart:
    type: str
    service: str
    sudo: bool = True

    def command(self, action: str = "restart", *args: str) -> list[str]:
        """The restart command of a systemd or init.d service (a systemd
        service is also started and stopped: action start or stop), or of a
        compose project, through the root helper (also actions state and
        logs, whose arguments follow)."""
        if self.type == "systemd":
            # without --no-ask-password systemctl waits on a polkit prompt
            cmd = ["systemctl", "--no-ask-password", action, self.service]
        elif self.type == "compose":
            cmd = [str(OMNIACLI_COMMAND), "compose-helper", self.service, action, *args]
        else:
            cmd = [f"/etc/init.d/{self.service}", action]
        return (["sudo", "-n"] + cmd) if self.sudo else cmd


@dataclass
class AutoUpdate:
    enabled: bool = False
    interval_minutes: int = 10
    window_start: datetime.time | None = None
    window_end: datetime.time | None = None

    def in_window(self, now: datetime.time) -> bool:
        return in_window(self.window_start, self.window_end, now)

    def window_label(self) -> str:
        return window_label(self.window_start, self.window_end)


@dataclass
class DemoSettings:
    """A demo server's database, made again from nothing at the times of
    cron: the modules installed, with Odoo's demo data or without, in a
    language (empty: English); Odoo 18 to 20 make the language loaded
    the new database's only active one (seen 2026-12-09)."""
    cron: str
    modules: list[str]
    demo_data: bool = False
    language: str = ""

    def to_dict(self) -> dict:
        data = {"cron": self.cron, "modules": list(self.modules), "demo_data": self.demo_data}
        if self.language:
            data["language"] = self.language
        return data


def check_cron(expr: str, where: str) -> str:
    """A crontab expression of 5 fields (minute hour day month weekday)."""
    expr = " ".join(str(expr or "").split())
    if len(expr.split(" ")) != 5 or not croniter.is_valid(expr):
        raise ConfigError(f"{where}: {expr!r} is not a crontab expression of 5 fields "
                          "(minute hour day-of-month month day-of-week)")
    return expr


def in_window(start: datetime.time | None, end: datetime.time | None, now: datetime.time) -> bool:
    """Whether now is in start-end (no window: always)."""
    if start is None or end is None:
        return True
    if start <= end:
        return start <= now < end
    # The window crosses midnight, e.g. 20:00-06:00
    return now >= start or now < end


def window_label(start: datetime.time | None, end: datetime.time | None) -> str:
    if start is None or end is None:
        return "always"
    return f"{start:%H:%M}-{end:%H:%M}"


@dataclass
class LinkSource:
    """Where an instance's database may be copied from: an instance of a
    server of a linked OmniaCLI (links file), backed up there and restored
    here; or (kind puller) the instance a puller connection reaches, link
    then naming the connection, server and role empty."""
    link: str
    server: str
    role: str
    kind: str = "link"

    @property
    def is_puller(self) -> bool:
        return self.kind == "puller"

    @property
    def label(self) -> str:
        if self.is_puller:
            return f"puller {self.link}"
        return f"{self.link} › {self.server}/{self.role}"

    def to_dict(self) -> dict:
        if self.is_puller:
            return {"puller": self.link}
        return {"link": self.link, "server": self.server, "role": self.role}


@dataclass
class Package:
    """A Debian package an instance is installed from (packages.py): url
    publishes the .deb, url.json its manifest (version, sha256, size) and
    url.json.sig the Ed25519 signature of that manifest, made with the
    private key of public_key. folder holds the downloaded file at a fixed
    path, the one sudoers allows to install."""
    url: str
    name: str
    public_key: str
    folder: Path
    server: str
    role: str

    @property
    def deb_path(self) -> Path:
        return self.folder / f"{self.server}_{self.role}.deb"

    @property
    def state_path(self) -> Path:
        """What was installed last: its checksum and version."""
        return self.folder / f"{self.server}_{self.role}.json"


@dataclass
class Instance:
    server: str
    role: str
    repositories: list[Repository]
    # None with restart type compose: the log is docker compose's
    # (plugin.log_service)
    log_file: Path | None
    restart: Restart
    # the plugin of the server's type (plugin_api.ServicePlugin), and its
    # settings of this instance (what its parse_options returned)
    plugin: Any = field(repr=False, compare=False)
    options: Any
    auto_update: AutoUpdate = field(default_factory=AutoUpdate)
    # the system user the type's programs run as, through sudo -n -u (for
    # Odoo the user of its service: its database login, filestore and venv);
    # None: as the user running OmniaCLI. git always runs as that user.
    run_as: str | None = None
    from_link: LinkSource | None = None
    # the base URL users open the instance at (its domain name); None: this
    # computer's localhost at the port the plugin knows
    domain: str | None = None
    # where a workspace's nginx site publishes it with https (https://<its
    # first name>), set by the app from the site as it is; not saved
    published: str | None = field(default=None, compare=False, repr=False)
    # the folder the Claude button of the server page opens a shell in, to
    # run claude there; None: no button
    claude_dir: Path | None = None
    # installed from a published Debian package, besides or instead of git
    package: Package | None = None

    @property
    def type(self) -> str:
        return self.plugin.name

    @property
    def web_url(self) -> str | None:
        """Where the instance's web interface is opened: its domain, else
        its workspace's published name, else http://localhost:<port>; None
        when none is known."""
        if self.domain:
            return self.domain
        if self.published:
            return self.published
        port = self.plugin.web_port(self)
        return f"http://localhost:{port}" if port else None

    @property
    def keeps_local_changes(self) -> bool:
        """A test instance without auto update may have uncommitted changes:
        someone works on it, and nothing pulls behind their back."""
        return self.role == "test" and not self.auto_update.enabled

    @property
    def key(self) -> str:
        return f"{self.server}/{self.role}"

    @property
    def log_label(self) -> str:
        """Where its log is read from, as the pages show it."""
        if self.log_file is not None:
            return str(self.log_file)
        service = self.plugin.log_service(self)
        return f"docker compose logs {service}" if service else "no log"

    @property
    def pid_file(self) -> Path:
        """Of an instance OmniaCLI starts itself, next to its log."""
        return self.log_file.with_suffix(".pid")

    def repository(self, name: str) -> Repository | None:
        return next((r for r in self.repositories if r.name == name), None)


@dataclass
class Server:
    name: str
    instances: dict[str, Instance]
    # a draft is saved but not live: no dashboard, no actions, no auto update
    # until "Test & activate" passes its checks
    status: str = "active"
    # a draft may be saved incomplete, and a server's plugin may be missing:
    # then it has no instances, data holds the roles as written and error
    # says what is wrong
    data: dict | None = None
    error: str | None = None
    # the plugin that serves it (plugins.DEFAULT_TYPE when the file names none)
    type: str = "odoo"
    # its plugin is not installed or is disabled (error says which)
    missing_plugin: bool = False
    # STAGES; parent: the production a test or develop server was made of
    stage: str = "production"
    parent: str | None = None
    # a demo server's settings (stage demo only)
    demo: DemoSettings | None = None

    @property
    def active(self) -> bool:
        """Live: active, and its plugin is there (a server whose plugin is
        missing keeps its status, and is live again with the plugin)."""
        return self.status == "active" and not self.missing_plugin

    @property
    def production(self) -> Instance | None:
        return self.instances.get("production")

    @property
    def test(self) -> Instance | None:
        return self.instances.get("test")


def server_text(server: Server) -> str:
    """What the Dashboard filters on: the name, and of each instance the
    service, repository names and branches, and the words its plugin gives
    (Odoo: the database)."""
    parts = [server.name]
    for inst in server.instances.values():
        parts += [*inst.plugin.search_text(inst), inst.restart.service, inst.domain or "",
                  inst.package.name if inst.package else ""]
        parts += [f"{r.name} {r.branch}" for r in inst.repositories]
    return " ".join(parts)


def matches(text: str, query: str) -> bool:
    """True when text contains every word of query, case insensitive."""
    text = text.lower()
    return all(w in text for w in query.lower().split())


def filter_servers(servers: list[Server], query: str = "") -> list[Server]:
    """The servers whose server_text contains every word of query."""
    return [s for s in servers if matches(server_text(s), query)]


@dataclass
class LinkAccess:
    """A linked OmniaCLI instance allowed in: its token's hash, its role and
    the local user it acts as (its shell sandbox on a server), none: "" ."""

    token: str
    role: str
    user: str = ""


@dataclass
class Access:
    """The credentials of one source: the main config or the users file."""

    users: dict[str, str] = field(default_factory=dict)  # {name: password hash}
    roles: dict[str, str] = field(default_factory=dict)  # {user name: role}
    tokens: dict[str, str] = field(default_factory=dict)  # MCP clients: {name: token hash}
    links: dict[str, LinkAccess] = field(default_factory=dict)
    token_roles: dict[str, str] = field(default_factory=dict)  # {MCP token name: role}
    # the users who may not log in (their sandbox kept), and the size in MB of
    # a user's shell sandbox when it is not the default of the Options page
    disabled: set[str] = field(default_factory=set)
    sandbox_mb: dict[str, int] = field(default_factory=dict)
    # {user name: email}: the author of the commits a flow's repository
    # block makes for that user (flows.py)
    emails: dict[str, str] = field(default_factory=dict)


@dataclass
class Settings:
    # {name: password hash}; their roles in user_roles (admin when missing).
    # users, user_roles, tokens and links join the main config's (fixed)
    # and the users file's (edited from the web interface): see set_web_access
    users: dict[str, str]
    backup_dir: Path
    jobs_dir: Path
    # the servers live in their own file, which the web interface rewrites
    servers_file: Path
    servers: dict[str, Server]
    # MCP clients: {name: "sha256$<hex>"} (omniacli new-token)
    tokens: dict[str, str] = field(default_factory=dict)
    user_roles: dict[str, str] = field(default_factory=dict)
    # linked instances: {name: LinkAccess} (omniacli new-link-token)
    links: dict[str, LinkAccess] = field(default_factory=dict)
    users_file: Path | None = None
    # the other OmniaCLI instances this one operates (Links page)
    links_file: Path | None = None
    link_targets: dict[str, LinkTarget] = field(default_factory=dict)
    # how the Dashboard's lists group their items (listgroups.py): {list: groups}
    groups_file: Path | None = None
    groups: dict[str, list] = field(default_factory=dict)
    # the scheduled actions (schedules.py) and the scripts they may run
    schedules_file: Path | None = None
    scripts_dir: Path | None = None
    # the options of the system (Options page)
    options_file: Path | None = None
    options: Options = field(default_factory=lambda: Options())
    # the pullers this instance relays (pullers.yaml, Pullers page)
    pullers_file: Path | None = None
    pullers: dict[str, PullerDef] = field(default_factory=dict)
    # the instances of this one published on a puller of a linked relay
    # (publications.yaml, readable by its owner only: it holds the keys)
    publications_file: Path | None = None
    publications: dict[str, Publication] = field(default_factory=dict)
    # the pullers of linked relays this one is a consumer of (connections.yaml,
    # readable by its owner only: it holds the keys)
    connections_file: Path | None = None
    connections: dict[str, PullerConnection] = field(default_factory=dict)
    # the plugins published for download (main configuration, plugins:)
    plugin_source: PluginSource = field(default_factory=lambda: PluginSource())
    # the customers' workspaces (workspaces.yaml, Workspaces page), and the
    # folders they may live in (main configuration, workspaces.storage)
    workspaces_file: Path | None = None
    # the git credentials of servers and workspaces (gitcredentials.py)
    credentials_file: Path | None = None
    # root's password of each VirtualBox template and VM made from one
    # (vbox.py), readable by its owner only
    vm_passwords_file: Path | None = None
    # the virtual machines (virtualmachines.py, Virtual machines page)
    virtual_machines_file: Path | None = None
    # where the builds' results are uploaded (uploads.py), with their
    # passwords: readable by its owner only
    uploads_file: Path | None = None
    # the build definitions (builds.py)
    builds_file: Path | None = None
    # the builds' working folders: the clones of their repositories, the
    # sources and output of each build (buildsources.py)
    builds_dir: Path | None = None
    # the drive letter the build machines see builds_dir/vm on (buildsources.py)
    builds_letter: str = "W"
    # OmniaCLI's folder on the disk of a build machine: virtualenvs, {local}
    builds_local: str = "C:\\omniacli"
    # the shared spaces of the virtual machines (vmshares.py)
    vm_shares_file: Path | None = None
    # the folders the VMs copied here are kept in (vmcopy.py)
    vm_storages_file: Path | None = None
    workspaces: dict[str, Workspace] = field(default_factory=dict)
    # {name: folder}; storage_error: why there are none usable (a list of before)
    storage_roots: dict[str, str] = field(default_factory=dict)
    storage_error: str = ""
    machine: str = MACHINE_SERVER
    token_roles: dict[str, str] = field(default_factory=dict)
    disabled: set[str] = field(default_factory=set)
    sandbox_mb: dict[str, int] = field(default_factory=dict)
    emails: dict[str, str] = field(default_factory=dict)
    fixed: Access = field(default_factory=Access)
    web: Access = field(default_factory=Access)

    def storage_problem(self, ws: Workspace) -> str | None:
        """Why ws cannot use its storage, None when it can (or has none yet)."""
        if ws.storage and self.storage_error:
            return f"{self.storage_error} (in the main configuration; the machine's admins set it)"
        if ws.storage and ws.storage not in self.storage_roots:
            return (f"the storage {ws.storage} of workspace {ws.name} is not one of workspaces.storage of the "
                    f"main configuration ({', '.join(self.storage_roots) or 'none'}): the machine's admins pick "
                    f"another on Settings › Workspaces, or list it again")
        return None

    def set_web_access(self, web: Access) -> None:
        """Make web current: the fixed credentials win a name clash."""
        self.web = web
        self.users = {**web.users, **self.fixed.users}
        self.user_roles = {**web.roles, **self.fixed.roles}
        self.tokens = {**web.tokens, **self.fixed.tokens}
        self.links = {**web.links, **self.fixed.links}
        self.token_roles = {**web.token_roles, **self.fixed.token_roles}
        # each user's own: a name of the main config takes its values there
        self.disabled = {n for n in web.disabled if n not in self.fixed.users} | self.fixed.disabled
        self.sandbox_mb = {**{n: mb for n, mb in web.sandbox_mb.items() if n not in self.fixed.users},
                           **self.fixed.sandbox_mb}
        self.emails = {**{n: e for n, e in web.emails.items() if n not in self.fixed.users}, **self.fixed.emails}

    def user_email(self, name: str) -> str:
        return self.emails.get(name, "")

    def user_disabled(self, name: str) -> bool:
        return name in self.disabled

    def user_sandbox_mb(self, name: str) -> int:
        """The size of name's shell sandbox: its own, else the Options page's."""
        return self.sandbox_mb.get(name, self.options.sandbox_default_mb)

    def user_role(self, name: str) -> str:
        return self.user_roles.get(name, "admin")

    def token_role(self, name: str) -> str:
        return self.token_roles.get(name, TOKEN_DEFAULT_ROLE)

    @property
    def logs_dir(self) -> Path:
        return logs_dir_of(self.jobs_dir)

    def active_servers(self) -> list[Server]:
        return [s for s in self.servers.values() if s.active]

    def instance(self, server: str, role: str, drafts: bool = False) -> Instance | None:
        """An instance of an active server, or also of a draft (drafts: for an
        admin's backup and its download; a draft saved incomplete has none).

        server/test of a production with no test of its own is the test of its
        only test server (docs/environments.md): what another machine, a
        schedule there or an MCP client named before the split still reaches.
        server/production of a test or develop server is its parent's
        production: what the server's dialogs (copy production to test) ask."""
        srv = self.servers.get(server)
        if srv is None or not (srv.active or drafts):
            return None
        found = srv.instances.get(role)
        if found is None and role == "test" and srv.stage == "production":
            tests = [c for c in self.children(server) if c.stage == "test" and (c.active or drafts)]
            if len(tests) == 1:
                found = tests[0].instances.get("test")
        if found is None and role == "production" and srv.parent:
            parent = self.servers.get(srv.parent)
            if parent is not None and (parent.active or drafts):
                found = parent.instances.get("production")
        return found

    def paired(self, server: str) -> Server | None:
        """The production and the test an action between them works on
        (merge, copy of production into test, their checks): a server of
        before holding both, or a test or develop server seen with the
        production of its parent (a Server named as the child, its two
        instances those of the two servers). None: no such pair, or one of
        the two not live."""
        srv = self.servers.get(server)
        if srv is None or not srv.active:
            return None
        if srv.production is not None and srv.test is not None:
            return srv
        parent = self.servers.get(srv.parent) if srv.parent else None
        if srv.test is None or parent is None or not parent.active or parent.production is None:
            return None
        return dataclasses.replace(srv, instances={"production": parent.production, "test": srv.test})

    def children(self, server: str) -> list[Server]:
        """The test and develop servers made of production server, by name."""
        return sorted((s for s in self.servers.values() if s.parent == server), key=lambda s: s.name)

    def all_instances(self) -> list[Instance]:
        """The instances of the active servers."""
        return [i for s in self.active_servers() for i in s.instances.values()]

    def workspace_of(self, server: str) -> str | None:
        """The workspace server is in, None: none."""
        return next((ws.name for ws in self.workspaces.values() if server in ws.servers), None)

    def memberships(self, user: str) -> tuple[tuple[str, str], ...]:
        """((workspace, role), ...) of user, by workspace name."""
        return tuple((ws.name, ws.members[user]) for ws in sorted(self.workspaces.values(), key=lambda w: w.name)
                     if user in ws.members)


def _require(data: dict, key: str, where: str):
    if key not in data or data[key] in (None, ""):
        raise ConfigError(f"{where}: missing '{key}'")
    return data[key]


def _parse_time(value, where: str) -> datetime.time:
    try:
        return datetime.datetime.strptime(str(value), "%H:%M").time()
    except ValueError as exc:
        raise ConfigError(f"{where}: invalid time '{value}', expected HH:MM") from exc


def _parse_auto_update(data: dict | None, where: str) -> AutoUpdate:
    data = data or {}
    # the web form sends an empty field as "": the same as no value, the default
    interval = data.get("interval_minutes")
    try:
        interval = 10 if interval in (None, "") else int(interval)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: interval_minutes {interval!r} is not a number") from None
    auto = AutoUpdate(enabled=bool(data.get("enabled", False)), interval_minutes=interval)
    if auto.interval_minutes < 1:
        raise ConfigError(f"{where}: interval_minutes must be >= 1")
    auto.window_start, auto.window_end = _parse_window(data.get("window"), where)
    return auto


def _parse_window(window, where: str) -> tuple[datetime.time | None, datetime.time | None]:
    """'HH:MM-HH:MM' (it may cross midnight); empty: none."""
    if not window:
        return None, None
    try:
        start, end = str(window).split("-")
    except ValueError as exc:
        raise ConfigError(f"{where}: window must be 'HH:MM-HH:MM'") from exc
    return _parse_time(start.strip(), where), _parse_time(end.strip(), where)


def _parse_instance(server: str, role: str, data: dict, logs_dir: Path | None, plugin) -> Instance:
    where = f"servers.{server}.{role}"
    repositories = []
    for idx, repo in enumerate(_require(data, "repositories", where)):
        rwhere = f"{where}.repositories[{idx}]"
        repositories.append(
            Repository(
                name=str(_require(repo, "name", rwhere)),
                path=Path(_require(repo, "path", rwhere)),
                branch=str(_require(repo, "branch", rwhere)),
                remote=str(repo.get("remote", "origin")),
            )
        )
    names = [r.name for r in repositories]
    if len(names) != len(set(names)):
        raise ConfigError(f"{where}: repository names must be unique")
    restart = _require(data, "restart", where)
    restart_type = _require(restart, "type", f"{where}.restart")
    if restart_type not in RESTART_TYPES:
        raise ConfigError(
            f"{where}.restart: type must be one of {', '.join(RESTART_TYPES)}"
        )
    if restart_type == "compose" and not plugin.has_compose:
        raise ConfigError(f"{where}.restart: {plugin.label} does not run in Docker Compose "
                          "(type compose)")
    if restart_type == "process":
        if not plugin.has_process:
            raise ConfigError(f"{where}.restart: {plugin.label} cannot be started by OmniaCLI "
                              "(type process)")
        if logs_dir is None:
            raise ConfigError(f"{where}.restart: type process needs the logs folder")
        # the output of the process OmniaCLI starts
        log_file = logs_dir / f"{server}_{role}.log"
        service = ""
    else:
        # compose: the log is docker compose's, read through the helper
        log_file = None if restart_type == "compose" else Path(_require(data, "log_file", where))
        service = str(_require(restart, "service", f"{where}.restart"))
        if restart_type == "compose" and not service.startswith("/"):
            raise ConfigError(f"{where}.restart.service: {service!r} is not the absolute path "
                              "of the compose project's folder")
    run_as = str(data.get("run_as") or "").strip() or None
    if run_as is not None:
        if not USER_NAME.fullmatch(run_as):
            raise ConfigError(f"{where}.run_as: {run_as!r} is not a user name")
        if restart_type == "process":
            # OmniaCLI stops its own process with a signal, which it may not
            # send to another user's process
            raise ConfigError(f"{where}.run_as: not available with restart type process")
    from_link = parse_link_source(data.get("from_link"), f"{where}.from_link")
    domain = _parse_domain(data.get("domain"), f"{where}.domain")
    claude_dir = str(data.get("claude_dir") or "").strip() or None
    if claude_dir is not None and not claude_dir.startswith("/"):
        raise ConfigError(f"{where}.claude_dir: {claude_dir!r} is not an absolute path")
    options = plugin.parse_options(data, where, restart_type)
    package = _parse_package(data.get("package"), f"{where}.package", server, role, logs_dir)
    return Instance(
        server=server,
        role=role,
        repositories=repositories,
        log_file=log_file,
        restart=Restart(
            type=restart_type,
            service=service,
            sudo=bool(restart.get("sudo", True)),
        ),
        plugin=plugin,
        options=options,
        auto_update=_parse_auto_update(data.get("auto_update"), f"{where}.auto_update"),
        run_as=run_as,
        from_link=from_link,
        domain=domain,
        claude_dir=Path(claude_dir) if claude_dir else None,
        package=package,
    )


# a Debian package name (Debian Policy 5.6.1)
PACKAGE_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]+")


def _parse_package(data, where: str, server: str, role: str, logs_dir: Path | None) -> Package | None:
    """{url, name, public_key}; empty or no url: none. The url is https (http
    only to this computer); the downloads go next to the logs folder."""
    from .packagesign import SigningError, parse_public_key

    if not data:
        return None
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a mapping of url, name and public_key")
    url = str(data.get("url") or "").strip()
    if not url:
        return None
    parts = urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if (parts.scheme not in ("https", "http") or (parts.scheme == "http" and not local)
            or not parts.hostname or parts.query or parts.fragment or parts.username
            or not parts.path.endswith(".deb")):
        raise ConfigError(f"{where}.url: {url!r} is not an https:// URL of a .deb")
    name = str(data.get("name") or "").strip()
    if not PACKAGE_NAME.fullmatch(name):
        raise ConfigError(f"{where}.name: {name!r} is not a Debian package name (api-server)")
    public_key = str(data.get("public_key") or "").strip()
    try:
        parse_public_key(public_key)
    except SigningError as exc:
        raise ConfigError(f"{where}.public_key: {exc}") from None
    if logs_dir is None:
        raise ConfigError(f"{where}: a package needs OmniaCLI's data folder")
    return Package(url=url, name=name, public_key=public_key, folder=logs_dir.parent / "packages",
                   server=server, role=role)


def _parse_domain(value, where: str) -> str | None:
    """A domain name (erp.example.com[:port], opened with https) or a whole
    http(s) URL, as the base URL without the trailing /; empty: none."""
    value = str(value or "").strip().rstrip("/")
    if not value:
        return None
    url = value if "://" in value else f"https://{value}"
    parts = urlsplit(url)
    try:
        parts.port
    except ValueError:
        raise ConfigError(f"{where}: {value!r} has no valid port") from None
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment
            or parts.username or parts.password or any(c.isspace() for c in url)):
        raise ConfigError(f"{where}: {value!r} is not a domain name (erp.example.com) "
                          "or an http(s)://host[:port][/path] URL")
    return url


def parse_link_source(data, where: str) -> LinkSource | None:
    """{link, server, role}, or {puller} (a puller connection); empty or no
    link: none."""
    if not data:
        return None
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a mapping of link, server and role, or of puller")
    connection = str(data.get("puller") or "").strip()
    if connection:
        if not SERVER_NAME.fullmatch(connection):
            raise ConfigError(f"{where}.puller: {connection!r} is not a name of letters, digits and . _ -")
        return LinkSource(link=connection, server="", role="", kind="puller")
    link = str(data.get("link") or "").strip()
    if not link:
        return None
    server = str(data.get("server") or "").strip()
    role = str(data.get("role") or "production").strip()
    for key, value in (("link", link), ("server", server)):
        if not SERVER_NAME.fullmatch(value):
            raise ConfigError(f"{where}.{key}: {value!r} is not a name of letters, digits and . _ -")
    if role not in ROLES:
        raise ConfigError(f"{where}.role: one of {', '.join(ROLES)}")
    return LinkSource(link=link, server=server, role=role)


def parse_servers(data: dict, logs_dir: Path | None = None) -> dict[str, Server]:
    """Parse the mapping {server name: {production: ..., test: ...}}.

    logs_dir: where the instances of restart type process log."""
    servers = {}
    for name, srv in (data or {}).items():
        name = str(name)
        if not SERVER_NAME.fullmatch(name):
            raise ConfigError(
                f"servers.{name}: the name may contain only letters, digits, '.', '_' and '-'"
            )
        if not isinstance(srv, dict):
            raise ConfigError(f"servers.{name}: must be a mapping")
        status = str(srv.get("status") or "active")
        if status not in SERVER_STATUSES:
            raise ConfigError(f"servers.{name}.status must be one of {', '.join(SERVER_STATUSES)}")
        from .plugins import DEFAULT_TYPE, registry  # the plugins import this module

        kind = str(srv.get("type") or DEFAULT_TYPE)
        written = {role: srv[role] for role in ROLES if srv.get(role)}
        stage, parent = _parse_stage(name, srv, written)
        if srv.get("demo") is not None:
            # kept as written by a server that does not parse (a draft)
            written = {**written, "demo": srv["demo"]}
        plugin = registry().get(kind)
        if plugin is None:
            # kept as written, without actions, until its plugin is there
            servers[name] = Server(name=name, instances={}, status=status, data=written,
                                   error=registry().why_missing(kind), type=kind, missing_plugin=True,
                                   stage=stage, parent=parent)
            continue
        try:
            servers[name] = _parse_server(name, srv, status, logs_dir, plugin)
            servers[name].demo = parse_demo(name, srv.get("demo"), plugin) if stage == "demo" else None
            if stage != "demo" and srv.get("demo") is not None:
                raise ConfigError(f"servers.{name}.demo: only a demo server has demo settings")
        except (ConfigError, TypeError, ValueError, AttributeError) as exc:
            if status != "draft":
                raise
            servers[name] = Server(name=name, instances={}, status=status, data=written,
                                   error=str(exc), type=kind)
        servers[name].stage, servers[name].parent = stage, parent
    return servers


def _parse_stage(name: str, srv: dict, written: dict) -> tuple[str, str | None]:
    """(stage, parent) of a server as written: a server that names no stage
    is a production when it has a production, else a test (as before stages)."""
    where = f"servers.{name}"
    stage = str(srv.get("stage") or ("production" if "production" in written or not written else "test"))
    if stage not in STAGES:
        raise ConfigError(f"{where}.stage must be one of {', '.join(STAGES)}")
    parent = str(srv.get("parent") or "").strip() or None
    if stage == "production":
        if parent is not None:
            raise ConfigError(f"{where}: a production has no parent (only a test or develop server has one)")
        if written and "production" not in written:
            raise ConfigError(f"{where}: a production server has its instance under 'production'")
    else:
        if "production" in written:
            raise ConfigError(f"{where}: a {stage} server has its instance under 'test', not 'production'")
        if parent is not None and stage == "demo":
            raise ConfigError(f"{where}: a demo server has no parent (its database is made from nothing)")
        if parent is not None and (not SERVER_NAME.fullmatch(parent) or parent == name):
            raise ConfigError(f"{where}.parent: {parent!r} is not another server's name")
    return stage, parent


def parse_demo(name: str, data, plugin) -> DemoSettings:
    """The demo settings of a demo server: when (cron), the modules, the
    demo data, the language; only for a type that makes a database again
    from nothing (plugin.has_demo_database)."""
    where = f"servers.{name}.demo"
    if not getattr(plugin, "has_demo_database", False):
        raise ConfigError(f"servers.{name}: a {plugin.label} server cannot be a demo server "
                          "(its type does not make a database from nothing)")
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a demo server needs when its database is made again (cron) "
                          "and the modules to install")
    cron = check_cron(data.get("cron"), f"{where}.cron")
    raw = data.get("modules")
    items = raw if isinstance(raw, list) else str(raw or "").split(",")
    modules = []
    for item in (str(m).strip() for m in items):
        if item and item not in modules:
            modules.append(item)
    if not modules:
        raise ConfigError(f"{where}.modules: at least one module to install")
    bad = [m for m in modules if not MODULE_NAME.fullmatch(m)]
    if bad:
        raise ConfigError(f"{where}.modules: {', '.join(bad)} is not a module name")
    language = str(data.get("language") or "").strip()
    if language and not LANGUAGE.fullmatch(language):
        raise ConfigError(f"{where}.language: {language!r} is not a language, as it_IT")
    return DemoSettings(cron=cron, modules=modules, demo_data=bool(data.get("demo_data", False)),
                        language=language)


def check_parents(servers: dict[str, Server]) -> None:
    """Every parent is a production of the file (a test or develop server
    of a production that is not there any more is refused, as the rest)."""
    for srv in servers.values():
        if srv.parent is None:
            continue
        parent = servers.get(srv.parent)
        if parent is None:
            raise ConfigError(f"servers.{srv.name}.parent: no server {srv.parent}")
        if parent.stage != "production":
            raise ConfigError(f"servers.{srv.name}.parent: {srv.parent} is a {parent.stage} server, not a production")


def _parse_server(name: str, srv: dict, status: str, logs_dir: Path | None, plugin) -> Server:
    instances = {
        role: _parse_instance(name, role, srv[role], logs_dir, plugin) for role in ROLES if srv.get(role)
    }
    if not instances:
        raise ConfigError(f"servers.{name}: define 'production' and/or 'test'")
    prod, test = instances.get("production"), instances.get("test")
    if prod and test:
        # merge to production pairs repositories by name
        missing = [r.name for r in test.repositories if not prod.repository(r.name)]
        if missing:
            raise ConfigError(
                f"servers.{name}: test repositories without a production "
                f"repository of the same name: {', '.join(missing)}"
            )
    return Server(name=name, instances=instances, status=status, type=plugin.name)


def instance_to_dict(instance: Instance) -> dict:
    auto = instance.auto_update
    data = {
        **instance.plugin.options_to_dict(instance.options),
        "log_file": str(instance.log_file),
        "restart": {
            "type": instance.restart.type,
            "service": instance.restart.service,
            "sudo": instance.restart.sudo,
        },
        "auto_update": {"enabled": auto.enabled, "interval_minutes": auto.interval_minutes},
        "repositories": [
            {"name": r.name, "path": str(r.path), "remote": r.remote, "branch": r.branch}
            for r in instance.repositories
        ],
    }
    if auto.window_start is not None and auto.window_end is not None:
        data["auto_update"]["window"] = auto.window_label()
    if instance.run_as is not None:
        data["run_as"] = instance.run_as
    if instance.domain is not None:
        data["domain"] = instance.domain
    if instance.claude_dir is not None:
        data["claude_dir"] = str(instance.claude_dir)
    if instance.from_link is not None:
        data["from_link"] = instance.from_link.to_dict()
    if instance.package is not None:
        pkg = instance.package
        data["package"] = {"url": pkg.url, "name": pkg.name, "public_key": pkg.public_key}
    if instance.restart.type == "process":
        # both follow from the type: the log is OmniaCLI's, there is no service
        del data["log_file"], data["restart"]["service"], data["restart"]["sudo"]
    if instance.log_file is None:
        del data["log_file"]
    return data


def server_to_dict(server: Server) -> dict:
    data = {"status": server.status, "type": server.type}
    if server.stage != "production":
        # a production is what a server of before is: nothing more written
        data["stage"] = server.stage
    if server.parent is not None:
        data["parent"] = server.parent
    if server.data is not None:
        data.update(server.data)
    if server.demo is not None:
        data["demo"] = server.demo.to_dict()
    data.update({role: instance_to_dict(i) for role, i in server.instances.items()})
    return data


def load_servers(path: Path, logs_dir: Path | None = None) -> dict[str, Server]:
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    servers = parse_servers(data.get("servers") or {}, logs_dir)
    check_parents(servers)
    return servers


def save_servers(path: Path, servers: dict[str, Server]) -> None:
    """Write the servers file atomically, keeping the previous one as .bak."""
    text = yaml.safe_dump(
        {"servers": {name: server_to_dict(srv) for name, srv in servers.items()}},
        sort_keys=False,
        allow_unicode=True,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    os.replace(tmp, path)


_TOKEN_HASH = re.compile(r"sha256\$[0-9a-f]{64}")


def _access_role(where: str, value, roles: tuple[str, ...] = ACCESS_ROLES) -> str:
    role = str(value or "")
    if role not in roles:
        raise ConfigError(f"{where}: role must be one of {', '.join(roles)}, not {role!r}")
    return role


USER_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}")


def parse_auth(auth: dict, where: str = "auth", need_user: bool = True) -> Access:
    """users (a hash, admin, or {password, role}), tokens and links ({token,
    role}) of the main config's auth section or of the users file."""
    users, roles, disabled, sandbox_mb, emails = {}, {}, set(), {}, {}
    for name, value in (auth.get("users") or {}).items():
        name = str(name)
        if isinstance(value, dict):
            users[name] = str(value.get("password") or "")
            roles[name] = _access_role(f"{where}.users.{name}", value.get("role"), USER_ROLES)
            if value.get("disabled", False) not in (True, False):
                raise ConfigError(f"{where}.users.{name}.disabled must be true or false")
            if value.get("disabled"):
                disabled.add(name)
            if "sandbox_mb" in value:
                sandbox_mb[name] = _whole(value["sandbox_mb"], f"{where}.users.{name}.sandbox_mb", SANDBOX_MB_LIMITS)
            if value.get("email"):
                email = str(value["email"]).strip()
                if not USER_EMAIL.fullmatch(email):
                    raise ConfigError(f"{where}.users.{name}.email: {email!r} is not an email address")
                emails[name] = email
        else:
            # the format before roles: such a user is an admin
            users[name], roles[name] = str(value), "admin"
        if not users[name]:
            raise ConfigError(f"{where}.users.{name}: password hash missing (omniacli hash-password)")
    if need_user and not users:
        raise ConfigError(f"{where}.users: at least one user is required")
    tokens, token_roles = {}, {}
    for name, value in (auth.get("tokens") or {}).items():
        name = str(name)
        if isinstance(value, dict):
            tokens[name] = str(value.get("token") or "")
            token_roles[name] = _access_role(f"{where}.tokens.{name}", value.get("role") or TOKEN_DEFAULT_ROLE)
        else:
            # the format before roles: what such a token could do then
            tokens[name], token_roles[name] = str(value), TOKEN_DEFAULT_ROLE
        if not _TOKEN_HASH.fullmatch(tokens[name]):
            raise ConfigError(f"{where}.tokens: {name} is not a token hash (omniacli new-token)")
    links = {}
    for name, value in (auth.get("links") or {}).items():
        name, value = str(name), value if isinstance(value, dict) else {}
        token = str(value.get("token") or "")
        if not _TOKEN_HASH.fullmatch(token):
            raise ConfigError(f"{where}.links.{name}: token is not a token hash (omniacli new-link-token)")
        user = str(value.get("user") or "")
        if user and not MEMBER_NAME.fullmatch(user):
            raise ConfigError(f"{where}.links.{name}.user: {user!r} is not a user name")
        links[name] = LinkAccess(token, _access_role(f"{where}.links.{name}", value.get("role")), user)
    return Access(users, roles, tokens, links, token_roles, disabled, sandbox_mb, emails)


def load_access(path: Path) -> Access:
    """The users file; none yet is no credentials."""
    if not path.exists():
        return Access()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    return parse_auth(data, where=path.name, need_user=False)


def _user_record(access: Access, name: str, password: str) -> dict:
    """A user of the users file: what is not the default is left out, so a
    file of before is written again as it was."""
    record = {"password": password, "role": access.roles.get(name, "admin")}
    if name in access.disabled:
        record["disabled"] = True
    if name in access.sandbox_mb:
        record["sandbox_mb"] = access.sandbox_mb[name]
    if access.emails.get(name):
        record["email"] = access.emails[name]
    return record


def save_access(path: Path, access: Access) -> None:
    """Write the users file atomically, readable by its owner only; its
    owner and group kept (root writing it from the command line, while
    OmniaCLI runs as its own user, must not take it away from it)."""
    data = {
        "users": {n: _user_record(access, n, h) for n, h in access.users.items()},
        "links": {n: {"token": link.token, "role": link.role, **({"user": link.user} if link.user else {})}
                  for n, link in access.links.items()},
        "tokens": {n: {"token": h, "role": access.token_roles.get(n, TOKEN_DEFAULT_ROLE)}
                   for n, h in access.tokens.items()},
    }
    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    try:
        was = path.stat()
    except FileNotFoundError:
        was = None
    if was is not None and os.geteuid() == 0 and (was.st_uid, was.st_gid) != (0, 0):
        os.chown(tmp, was.st_uid, was.st_gid)
    os.replace(tmp, path)


# an SSH host key as a known_hosts line has it, without the host: type and key
SSH_HOST_KEY = re.compile(r"(ssh-ed25519|ecdsa-sha2-nistp(256|384|521)|ssh-rsa) [A-Za-z0-9+/]+={0,2}")
SSH_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}|\[?[0-9A-Fa-f:]+\]?")
SSH_USER = re.compile(r"[a-z_][a-z0-9_.-]{0,31}")


@dataclass
class SshRoute:
    """The SSH server a link goes through: OmniaCLI keeps ssh -L open to it
    (sshlinks.py) and reaches the link's URL from there."""

    host: str
    user: str
    host_key: str  # the server's key, "<type> <base64>": no other is accepted
    port: int = 22

    def to_dict(self) -> dict:
        return {"host": self.host, "port": self.port, "user": self.user, "host_key": self.host_key}


@dataclass
class LinkTarget:
    name: str
    # the other instance's base URL, https://…; with ssh, http:// as the SSH
    # server reaches it (http://127.0.0.1:8090: the tunnel carries it encrypted)
    url: str
    token: str  # in clear: it is sent with every request
    ca_file: str = ""  # a CA bundle for a certificate of the customer's own CA
    ssh: SshRoute | None = None
    # with ssh: the port of this machine its tunnel listens on (sshlinks.py)
    local_port: int = field(default=0, compare=False, repr=False)
    # the users here who may use it besides the admins (who use every link);
    # not compared: a change of them is no new client (links.py)
    users: tuple[str, ...] = field(default=(), compare=False)

    def usable_by(self, name: str, admin: bool) -> bool:
        """An admin uses every link; another user one that lists it."""
        return admin or name in self.users

    @property
    def address(self) -> str:
        """Where the requests go: the URL, or with ssh the tunnel's port here."""
        if self.ssh is None:
            return self.url
        path = urlsplit(self.url).path.rstrip("/")
        return f"http://127.0.0.1:{self.local_port or 9}{path}"

    @property
    def remote(self) -> tuple[str, int]:
        """With ssh: host and port the SSH server forwards to (permitopen)."""
        parts = urlsplit(self.url)
        return parts.hostname or "", parts.port or 80

    def to_dict(self) -> dict:
        data = {"url": self.url, "token": self.token}
        if self.ca_file:
            data["ca_file"] = self.ca_file
        if self.ssh is not None:
            data["ssh"] = self.ssh.to_dict()
        if self.users:
            data["users"] = list(self.users)
        return data


def check_ssh_address(where: str, host, port) -> tuple[str, int]:
    """An SSH server's host and port (22 when empty): a name or an address,
    never something ssh would take as an option."""
    host = str(host or "").strip()
    if not SSH_HOST.fullmatch(host):
        raise ConfigError(f"{where}.ssh.host: {host!r} is not a host name or an IP address")
    port = port or 22
    if isinstance(port, bool) or not str(port).isdigit() or not 1 <= int(port) <= 65535:
        raise ConfigError(f"{where}.ssh.port: {port!r} is not a port")
    return host, int(port)


def parse_ssh_route(where: str, data) -> SshRoute | None:
    """A link's ssh: host, port, user and the host key; empty is no SSH."""
    if not data:
        return None
    if not isinstance(data, dict):
        raise ConfigError(f"{where}.ssh must be a mapping")
    host, port = check_ssh_address(where, data.get("host"), data.get("port"))
    user = str(data.get("user") or "").strip()
    if not SSH_USER.fullmatch(user):
        raise ConfigError(f"{where}.ssh.user: {user!r} is not a user name")
    host_key = " ".join(str(data.get("host_key") or "").split()[:2])
    if not SSH_HOST_KEY.fullmatch(host_key):
        raise ConfigError(f"{where}.ssh.host_key: the server's key is missing (Fetch host key)")
    try:
        # the key names its own type first
        raw = base64.b64decode(host_key.split()[1], validate=True)
        ok = raw[4:4 + int.from_bytes(raw[:4], "big")].decode() == host_key.split()[0]
        # an ed25519 key is its type and 32 bytes
        ok = ok and (host_key.split()[0] != "ssh-ed25519" or len(raw) == 51)
    except (ValueError, UnicodeDecodeError):
        ok = False
    if not ok:
        raise ConfigError(f"{where}.ssh.host_key: not a key of type {host_key.split()[0]}")
    return SshRoute(host.strip("[]"), user, host_key, port)


def parse_link(name: str, data: dict) -> LinkTarget:
    if not SERVER_NAME.fullmatch(name):
        raise ConfigError(f"links.{name}: a name is letters, digits and . _ - (it is part of URLs)")
    url = str(data.get("url") or "").strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment:
        raise ConfigError(f"links.{name}: url must be http(s)://host[:port][/path]")
    token = str(data.get("token") or "").strip()
    if not token:
        raise ConfigError(f"links.{name}: token missing (the other instance creates it on its Users page)")
    ca_file = str(data.get("ca_file") or "").strip()
    if ca_file and not Path(ca_file).is_file():
        raise ConfigError(f"links.{name}: ca_file {ca_file} is not a file")
    ssh = parse_ssh_route(f"links.{name}", data.get("ssh"))
    if ssh is not None and parts.scheme != "http":
        # the tunnel ends on this machine: a certificate would not match it
        raise ConfigError(f"links.{name}: through SSH the url is http://, as the SSH server reaches OmniaCLI "
                          "(http://127.0.0.1:8090); SSH encrypts it")
    users = data.get("users") or []
    if not isinstance(users, list) or not all(isinstance(u, str) and MEMBER_NAME.fullmatch(u) for u in users):
        raise ConfigError(f"links.{name}.users: a list of user names")
    return LinkTarget(name, url, token, ca_file, ssh, users=tuple(sorted(set(users))))


def load_links(path: Path) -> dict[str, LinkTarget]:
    """The links file; none yet is no links."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    links = data.get("links") or {}
    if not isinstance(links, dict):
        raise ConfigError(f"{path}: links must be a mapping")
    return {str(name): parse_link(str(name), value or {}) for name, value in links.items()}


def save_links(path: Path, links: dict[str, LinkTarget]) -> None:
    """Write the links file atomically, readable by its owner only: it holds the tokens."""
    text = yaml.safe_dump({"links": {n: link.to_dict() for n, link in links.items()}},
                          sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def load_groups(path: Path) -> dict[str, list]:
    """The groups of the Dashboard's lists (listgroups.py); none yet is none."""
    try:
        return listgroups.load(path)
    except listgroups.GroupsError as exc:
        raise ConfigError(str(exc)) from exc


# a workspace's name is part of URLs, of folders and of systemd unit names
WORKSPACE_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
# the domain production answers on (test: test.<domain>)
DOMAIN_NAME = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
# the users of a workspace: names as the Users page makes them
MEMBER_NAME = re.compile(r"[A-Za-z0-9._@-]{1,64}")
# what a workspace may use; a limit not set is no limit
WORKSPACE_LIMITS = ("disk_gb", "cpus", "memory_gb", "instances")
# a subdomain of a workspace's domain (and of test.<domain>): one label
SUBDOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# the label of the test names, never an instance's or a subdomain's
TEST_LABEL = "test"
# where the certificate of a workspace's names comes from
CERTIFICATES = ("letsencrypt", "own")


@dataclass
class Workspace:
    """A customer's closed part of the machine: its servers, and the users
    who see them, each with its role there. Set by the users of the machine
    (classes of users: README, Workspaces)."""

    name: str
    label: str = ""
    domain: str = ""
    # one of the storage roots of the main configuration (workspaces.storage)
    storage: str = ""
    limits: dict[str, float] = field(default_factory=dict)
    servers: list[str] = field(default_factory=list)
    members: dict[str, str] = field(default_factory=dict)  # {user name: role}
    # the names (README, Domains of a workspace): the instance on <domain>
    # and test.<domain>, the subdomains {<sub>: instance}, the certificate
    main: str = ""
    subdomains: dict[str, str] = field(default_factory=dict)
    certificate: str = "letsencrypt"
    # the bounds of the editable Odoo parameters for this workspace, set by
    # the machine's admins over the template's: {name: [min, max]}
    parameter_bounds: dict[str, list[int]] = field(default_factory=dict)
    # what the instances not created yet were asked with, kept until they are
    # (docs/workspaces.md, An instance not created): {instance: {template,
    # values, demo (None: production and test), job, error}}
    not_created: dict[str, dict] = field(default_factory=dict)

    def instances(self) -> list[str]:
        """The instances of the workspace: its servers <name>-<instance>."""
        prefix = f"{self.name}-"
        return [s[len(prefix):] for s in self.servers if s.startswith(prefix) and len(s) > len(prefix)]

    def to_dict(self) -> dict:
        data: dict[str, Any] = {"label": self.label}
        if self.domain:
            data["domain"] = self.domain
        if self.storage:
            data["storage"] = self.storage
        if self.limits:
            data["limits"] = dict(self.limits)
        data["servers"] = list(self.servers)
        data["members"] = dict(self.members)
        if self.main:
            data["main"] = self.main
        if self.subdomains:
            data["subdomains"] = dict(self.subdomains)
        if self.certificate != "letsencrypt":
            data["certificate"] = self.certificate
        if self.parameter_bounds:
            data["parameter_bounds"] = {k: list(v) for k, v in self.parameter_bounds.items()}
        if self.not_created:
            data["not_created"] = {k: dict(v) for k, v in self.not_created.items()}
        return data


def _parse_not_created(data) -> dict[str, dict]:
    """Workspace.not_created as written. Only what a form was filled with: an
    entry that does not read is left out, it never stops OmniaCLI. The values
    are checked when the instance is created."""
    found = {}
    for name, entry in (data.items() if isinstance(data, dict) else ()):
        if not WORKSPACE_NAME.fullmatch(str(name)) or not isinstance(entry, dict):
            continue
        values, demo = entry.get("values"), entry.get("demo")
        found[str(name)] = {
            "template": str(entry.get("template") or ""),
            "values": {str(k): str(v) for k, v in values.items()} if isinstance(values, dict) else {},
            "demo": dict(demo) if isinstance(demo, dict) else None,
            "job": str(entry.get("job") or ""),
            "error": str(entry.get("error") or ""),
        }
    return found


def parse_workspace(name: str, data: dict, storage_roots=()) -> Workspace:
    where = f"workspaces.{name}"
    if not WORKSPACE_NAME.fullmatch(name):
        raise ConfigError(f"{where}: a name is 1-32 lower case letters, digits and -, "
                          "not starting or ending with -")
    data = data if isinstance(data, dict) else {}
    label = str(data.get("label") or "").strip()
    if len(label) > 100:
        raise ConfigError(f"{where}.label: at most 100 characters")
    domain = str(data.get("domain") or "").strip().lower()
    if domain and not DOMAIN_NAME.fullmatch(domain):
        raise ConfigError(f"{where}.domain: {domain!r} is not a domain name")
    # kept even when it is no storage root any more (taken out of the main
    # configuration): the workspace is then unusable until an admin picks
    # another (Settings.storage_problem), OmniaCLI still starts
    storage = str(data.get("storage") or "").strip()
    limits = {}
    for key, value in (data.get("limits") or {}).items():
        if key not in WORKSPACE_LIMITS:
            raise ConfigError(f"{where}.limits: {key} is not one of {', '.join(WORKSPACE_LIMITS)}")
        if value in (None, ""):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}.limits.{key}: {value!r} is not a number") from None
        if number <= 0 or (key == "instances" and not number.is_integer()):
            raise ConfigError(f"{where}.limits.{key}: {value!r} is not a positive "
                              + ("whole number" if key == "instances" else "number"))
        limits[key] = int(number) if number.is_integer() else number
    servers = [str(s).strip() for s in data.get("servers") or [] if str(s).strip()]
    bad = [s for s in servers if not SERVER_NAME.fullmatch(s)]
    if bad:
        raise ConfigError(f"{where}.servers: {', '.join(bad)} is not a server name")
    members = {}
    for user, role in (data.get("members") or {}).items():
        user = str(user)
        if not MEMBER_NAME.fullmatch(user):
            raise ConfigError(f"{where}.members: {user!r} is not a user name")
        members[user] = _access_role(f"{where}.members.{user}", role)
    ws = Workspace(name, label, domain, storage, limits, list(dict.fromkeys(servers)), members)
    instances = ws.instances()
    main = str(data.get("main") or "").strip()
    if main and main not in instances:
        raise ConfigError(f"{where}.main: {main} is not an instance of the workspace")
    subdomains = {}
    for sub, instance in (data.get("subdomains") or {}).items():
        sub, instance = str(sub).strip().lower(), str(instance or "").strip()
        if not SUBDOMAIN.fullmatch(sub) or sub == TEST_LABEL:
            raise ConfigError(f"{where}.subdomains: {sub!r} is not a subdomain (one label a-z 0-9 -, not {TEST_LABEL})")
        if sub in instances:
            raise ConfigError(f"{where}.subdomains: {sub} is the name of an instance already")
        if instance not in instances:
            raise ConfigError(f"{where}.subdomains.{sub}: {instance!r} is not an instance of the workspace")
        subdomains[sub] = instance
    certificate = str(data.get("certificate") or "letsencrypt")
    if certificate not in CERTIFICATES:
        raise ConfigError(f"{where}.certificate: one of {', '.join(CERTIFICATES)}, not {certificate!r}")
    bounds = {}
    for key, value in (data.get("parameter_bounds") or {}).items():
        try:
            low, high = (int(v) for v in value)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}.parameter_bounds.{key}: [min, max], two whole numbers") from None
        if not re.fullmatch(r"[a-z_]{1,40}", str(key)) or low > high:
            raise ConfigError(f"{where}.parameter_bounds.{key}: a parameter name and min <= max")
        bounds[str(key)] = [low, high]
    return replace(ws, main=main, subdomains=subdomains, certificate=certificate, parameter_bounds=bounds,
                   not_created=_parse_not_created(data.get("not_created")))


def parse_workspaces(data, storage_roots=()) -> dict[str, Workspace]:
    if not isinstance(data, dict):
        raise ConfigError("workspaces must be a mapping {name: workspace}")
    found = {str(name): parse_workspace(str(name), value, storage_roots) for name, value in data.items()}
    # a server is in one workspace at most, and so is a domain
    owner: dict[str, str] = {}
    for ws in found.values():
        for srv in ws.servers:
            if srv in owner:
                raise ConfigError(f"server {srv} is in two workspaces: {owner[srv]} and {ws.name}")
            owner[srv] = ws.name
    domains: dict[str, str] = {}
    for ws in found.values():
        if ws.domain and ws.domain in domains:
            raise ConfigError(f"domain {ws.domain} is in two workspaces: {domains[ws.domain]} and {ws.name}")
        domains[ws.domain] = ws.name
    # every name of a workspace is under its domain: no domain under another's
    for domain, ws_name in domains.items():
        for other, other_ws in domains.items():
            if domain and other and domain != other and domain.endswith("." + other):
                raise ConfigError(f"domain {domain} of workspace {ws_name} is under {other} of workspace {other_ws}")
    return found


def web_names(domain: str, instances, main: str = "", subdomains: dict[str, str] | None = None) -> list[dict]:
    """The names each instance and role of a workspace answers on:
    [{instance, role, names}], production first. The main instance takes
    <domain> and test.<domain>; every instance <instance>.<domain> and
    <instance>.test.<domain>; a subdomain <sub>.<domain> and <sub>.test.<domain>.
    instances: names (production and test each), or {name: its roles}: an
    instance with no production (a demo instance, test only) answers on the
    production's names, it is what its visitors open."""
    found = []
    roles_of = instances if isinstance(instances, dict) else dict.fromkeys(instances, ("production", "test"))
    for instance, roles in roles_of.items():
        subs = [sub for sub, target in (subdomains or {}).items() if target == instance]
        bases = (("production", domain), ("test", f"{TEST_LABEL}.{domain}")) if "production" in roles \
            else (("test", domain),) if "test" in roles else ()
        for role, base in bases:
            names = ([base] if instance == main else []) + [f"{label}.{base}" for label in (instance, *subs)]
            long = [n for n in names if len(n) > 253]
            if long:
                raise ConfigError(f"{long[0]} is longer than a domain name may be (253)")
            found.append({"instance": instance, "role": role, "names": names})
    return found


def load_workspaces(path: Path, storage_roots=()) -> dict[str, Workspace]:
    """The workspaces file; none yet is no workspaces."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        return parse_workspaces(data.get("workspaces") or {}, storage_roots)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def save_workspaces(path: Path, workspaces: dict[str, Workspace]) -> None:
    text = yaml.safe_dump({"workspaces": {n: ws.to_dict() for n, ws in workspaces.items()}},
                          sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def parse_machine(value, service_user: str | None = None) -> str:
    """The kind of this machine: machine of the main configuration (root
    writes it, the service only reads it); without it development for a
    service run as another user (OMNIACLI_USER of /etc/default/omniacli, which
    root writes too), otherwise server, the restricted one."""
    if value is not None:
        if value not in MACHINE_KINDS:
            raise ConfigError(f"machine: {value!r} is not one of {', '.join(MACHINE_KINDS)}")
        return value
    # empty or omniacli: the package's own user, as postinst takes them
    return MACHINE_DEVELOPMENT if service_user and service_user != "omniacli" else MACHINE_SERVER


# the storage the workspaces live in when the main configuration lists none
# (workspaces.storage missing): root's, made by the package (postinst) when
# the workspaces are allowed
DEFAULT_STORAGE = "/srv/omniacli/default_workspace"
DEFAULT_STORAGE_NAME = "default"
# a storage's name: what the workspaces and every path of root's use, so its
# folder may change (a new disk) and the name stays
STORAGE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


# where the root helper binds each folder of workspaces.storage (a systemd
# bind mount, README, Workspaces): root uses only these paths, which nobody
# else can move, so the folders above a storage may be anyone's
STORAGE_BASE = "/var/lib/omniacli-storage"


def bound_root(storage: str) -> str:
    """The root path the storage named storage is bound on: its name, which a
    new folder of it (another disk) keeps."""
    return f"{STORAGE_BASE}/{storage}"


def parse_storage_roots(data) -> dict[str, str]:
    """workspaces.storage of the main configuration: {name: folder}, the
    storages a workspace may live in, each a name (a-z 0-9 -) and an
    absolute, real path (no symbolic links). Missing (or null): the default
    one, {default: DEFAULT_STORAGE}; empty: none. A list of folders (the
    format of before, no names) is refused: StorageListError."""
    data = data if isinstance(data, dict) else {}
    value = data.get("storage")
    if value is None:
        return {DEFAULT_STORAGE_NAME: DEFAULT_STORAGE}
    if isinstance(value, list):
        raise StorageListError(
            "workspaces.storage is a list of folders: give each a name (name: folder), as "
            f"{DEFAULT_STORAGE_NAME}: {DEFAULT_STORAGE}")
    if not isinstance(value, dict):
        raise ConfigError("workspaces.storage must be {name: folder}")
    roots, folders = {}, {}
    for name, folder in value.items():
        name = str(name).strip()
        if not STORAGE_NAME.fullmatch(name):
            raise ConfigError(f"workspaces.storage: {name!r} is not a storage name (a-z 0-9 -, 32 at most)")
        root = str(folder or "").strip().rstrip("/")
        # in a sudoers line too (packaging: postinst): no space, no wildcard
        if not re.fullmatch(r"(/[A-Za-z0-9._-]+)+", root) or "/../" in root + "/" or "/./" in root + "/":
            raise ConfigError(f"workspaces.storage.{name}: {folder!r} is not an absolute path of letters, digits "
                              "and . _ -")
        if root in folders:
            raise ConfigError(f"workspaces.storage: {name} and {folders[root]} are the same folder {root}")
        roots[name], folders[root] = root, name
    return roots


class StorageListError(ConfigError):
    """workspaces.storage in the format of before: OmniaCLI still starts, its
    workspaces unusable until the storages have names."""


# the text size of the shell pages, in pixels
SHELL_FONT_SIZE = 14
SHELL_FONT_SIZES = (8, 40)
# tunnels: closed after this many hours without traffic (TUNNEL_IDLE_HOURS
# the limits); the local address and ports they listen on
TUNNEL_IDLE = 4
TUNNEL_IDLE_HOURS = (1, 720)
TUNNEL_BIND = "127.0.0.1"
TUNNEL_PORTS = "18000-18099"
# the shell sandbox of a user on a server (sandboxhelper.py): the size in MB
# of its disk when the user has none of its own, and the limits of a size
SANDBOX_MB = 100
SANDBOX_MB_LIMITS = (50, 102400)


@dataclass
class Options:
    """The options of the system, set on the Options page (admin)."""

    shell_font_size: int = SHELL_FONT_SIZE
    tunnel_idle_hours: int = TUNNEL_IDLE
    tunnel_bind: str = TUNNEL_BIND
    tunnel_ports: str = TUNNEL_PORTS
    sandbox_default_mb: int = SANDBOX_MB


def _whole(value, where: str, limits: tuple[int, int]) -> int:
    low, high = limits
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{where} must be a whole number from {low} to {high}")
    return value


def parse_options(data) -> Options:
    data = data if isinstance(data, dict) else {}
    shell = data.get("shell") or {}
    tunnel = data.get("tunnel") or {}
    sandbox = data.get("sandbox") or {}
    if not isinstance(shell, dict) or not isinstance(tunnel, dict) or not isinstance(sandbox, dict):
        raise ConfigError("shell, tunnel and sandbox must be mappings")
    sandbox_mb = _whole(sandbox.get("default_mb", SANDBOX_MB), "sandbox.default_mb", SANDBOX_MB_LIMITS)
    size = _whole(shell.get("font_size", SHELL_FONT_SIZE), "shell.font_size", SHELL_FONT_SIZES)
    idle = _whole(tunnel.get("idle_hours", TUNNEL_IDLE), "tunnel.idle_hours", TUNNEL_IDLE_HOURS)
    bind = str(tunnel.get("bind", TUNNEL_BIND)).strip()
    try:
        ipaddress.ip_address(bind)
    except ValueError:
        raise ConfigError(f"tunnel.bind: {bind!r} is not an IP address (127.0.0.1, 0.0.0.0...)") from None
    ports = str(tunnel.get("ports", TUNNEL_PORTS)).strip()
    match = re.fullmatch(r"(\d+)(?:-(\d+))?", ports)
    low, high = (int(match[1]), int(match[2] or match[1])) if match else (0, 0)
    if not 1024 <= low <= high <= 65535:
        raise ConfigError(f"tunnel.ports: {ports!r} must be a port or a range low-high, from 1024 to 65535")
    return Options(shell_font_size=size, tunnel_idle_hours=idle, tunnel_bind=bind, tunnel_ports=ports,
                   sandbox_default_mb=sandbox_mb)


def load_options(path: Path) -> Options:
    """The options file; none yet is the defaults."""
    if not path.exists():
        return Options()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        return parse_options(data)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def save_options(path: Path, options: Options) -> None:
    text = yaml.safe_dump({"shell": {"font_size": options.shell_font_size},
                           "tunnel": {"idle_hours": options.tunnel_idle_hours, "bind": options.tunnel_bind,
                                      "ports": options.tunnel_ports},
                           "sandbox": {"default_mb": options.sandbox_default_mb}}, sort_keys=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# the limits of a puller: hours a file and a report are kept, MiB of a file
PULLER_KEEP_HOURS = 24
PULLER_KEEP_LIMITS = (1, 720)
PULLER_FILE_MIB = 10240
PULLER_FILE_LIMITS = (1, 1 << 20)
_LINK_NAME = re.compile(r"[A-Za-z0-9._@-]{1,64}")


@dataclass
class PullerDef:
    """A puller this instance relays (puller.py): the link (Users page) of
    the producer, the OmniaCLI whose instance it serves, and those of its
    consumers. The link names are those of auth.links."""

    name: str
    producer: str
    consumers: list[str] = field(default_factory=list)
    keep_hours: int = PULLER_KEEP_HOURS
    max_file_mib: int = PULLER_FILE_MIB

    def part(self, link: str) -> str | None:
        """producer, consumer or None: what the link is in this puller."""
        if link == self.producer:
            return "producer"
        return "consumer" if link in self.consumers else None

    def to_dict(self) -> dict:
        return {"producer": self.producer, "consumers": list(self.consumers),
                "keep_hours": self.keep_hours, "max_file_mib": self.max_file_mib}


def parse_puller(name: str, data) -> PullerDef:
    where = f"pullers.{name}"
    if not SERVER_NAME.fullmatch(name) or len(name) > 64:
        raise ConfigError(f"{where}: a name is letters, digits and . _ - (it is part of URLs)")
    data = data if isinstance(data, dict) else {}
    producer = str(data.get("producer") or "").strip()
    if not _LINK_NAME.fullmatch(producer):
        raise ConfigError(f"{where}.producer: the name of a link of the Users page")
    consumers = data.get("consumers") or []
    if not isinstance(consumers, list):
        raise ConfigError(f"{where}.consumers: a list of names of links of the Users page")
    consumers = list(dict.fromkeys(str(c).strip() for c in consumers if str(c).strip()))
    bad = [c for c in consumers if not _LINK_NAME.fullmatch(c)]
    if bad:
        raise ConfigError(f"{where}.consumers: {', '.join(bad)} is not a link name")
    if not consumers:
        raise ConfigError(f"{where}.consumers: at least one")
    if producer in consumers:
        raise ConfigError(f"{where}: {producer} cannot be the producer and a consumer")
    keep = _whole(data.get("keep_hours", PULLER_KEEP_HOURS), f"{where}.keep_hours", PULLER_KEEP_LIMITS)
    size = _whole(data.get("max_file_mib", PULLER_FILE_MIB), f"{where}.max_file_mib", PULLER_FILE_LIMITS)
    return PullerDef(name, producer, consumers, keep, size)


def load_pullers(path: Path) -> dict[str, PullerDef]:
    """The pullers file; none yet is no pullers."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    pullers = data.get("pullers") or {}
    if not isinstance(pullers, dict):
        raise ConfigError(f"{path}: pullers must be a mapping")
    try:
        return {str(name): parse_puller(str(name), value) for name, value in pullers.items()}
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def save_pullers(path: Path, pullers: dict[str, PullerDef]) -> None:
    text = yaml.safe_dump({"pullers": {n: p.to_dict() for n, p in pullers.items()}},
                          sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# what a publication may let its consumers do, each off unless enabled
PUBLISHED_COMMANDS = ("backup", "start", "stop", "restart")


@dataclass
class Exposed:
    """A command a publication lets the consumers send: enabled, and the
    hours it is taken in (AutoUpdate's window: none is always)."""

    enabled: bool = False
    window_start: datetime.time | None = None
    window_end: datetime.time | None = None

    def in_window(self, now: datetime.time) -> bool:
        return in_window(self.window_start, self.window_end, now)

    def window_label(self) -> str:
        return window_label(self.window_start, self.window_end)


@dataclass
class Publication:
    """An instance of this OmniaCLI published as the producer of a puller of
    a relay this one links to (publisher.py). key: the puller's key (text
    opk1-...), empty for none."""

    instance: str  # server/role
    link: str
    puller: str
    key: str = ""
    commands: dict[str, Exposed] = field(default_factory=dict)

    def exposed(self, action: str) -> Exposed:
        return self.commands.get(action) or Exposed()

    def to_dict(self) -> dict:
        data = {"link": self.link, "puller": self.puller}
        if self.key:
            data["key"] = self.key
        data["commands"] = {}
        for action in PUBLISHED_COMMANDS:
            rule = self.exposed(action)
            entry = {"enabled": rule.enabled}
            if rule.window_start is not None and rule.window_end is not None:
                entry["window"] = rule.window_label()
            data["commands"][action] = entry
        return data


def parse_publication(instance: str, data) -> Publication:
    where = f"publications.{instance}"
    server, _, role = instance.partition("/")
    if not SERVER_NAME.fullmatch(server) or role not in ROLES:
        raise ConfigError(f"{where}: an instance is server/role (production or test)")
    data = data if isinstance(data, dict) else {}
    link, name = str(data.get("link") or "").strip(), str(data.get("puller") or "").strip()
    for key, value in (("link", link), ("puller", name)):
        if not SERVER_NAME.fullmatch(value):
            raise ConfigError(f"{where}.{key}: {value!r} is not a name of letters, digits and . _ -")
    key = str(data.get("key") or "").strip()
    if key:
        from .pullcrypto import PullerCryptoError, parse_key  # it imports cryptography

        try:
            parse_key(key)
        except PullerCryptoError as exc:
            raise ConfigError(f"{where}.key: {exc}") from None
    commands = data.get("commands") or {}
    if not isinstance(commands, dict):
        raise ConfigError(f"{where}.commands: a mapping of {', '.join(PUBLISHED_COMMANDS)}")
    unknown = [str(c) for c in commands if c not in PUBLISHED_COMMANDS]
    if unknown:
        raise ConfigError(f"{where}.commands: {', '.join(unknown)} is not one of {', '.join(PUBLISHED_COMMANDS)}")
    exposed = {}
    for action in PUBLISHED_COMMANDS:
        entry = commands.get(action) or {}
        if not isinstance(entry, dict):
            raise ConfigError(f"{where}.commands.{action}: a mapping of enabled and window")
        start, end = _parse_window(entry.get("window"), f"{where}.commands.{action}")
        exposed[action] = Exposed(bool(entry.get("enabled", False)), start, end)
    return Publication(instance, link, name, key, exposed)


def load_publications(path: Path) -> dict[str, Publication]:
    """The publications file; none yet is no publications."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    found = data.get("publications") or {}
    if not isinstance(found, dict):
        raise ConfigError(f"{path}: publications must be a mapping")
    try:
        return {str(k): parse_publication(str(k), v) for k, v in found.items()}
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def save_publications(path: Path, publications: dict[str, Publication]) -> None:
    """Write the publications file atomically, readable by its owner only: it holds the keys."""
    text = yaml.safe_dump({"publications": {k: p.to_dict() for k, p in publications.items()}},
                          sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


@dataclass
class PullerConnection:
    """This OmniaCLI as a consumer of a puller of a relay it links to
    (consumer.py): the instance the puller's producer publishes, operated from
    here. key: the puller's key (text opk1-...), empty for none."""

    name: str
    link: str
    puller: str
    key: str = ""

    def to_dict(self) -> dict:
        data = {"link": self.link, "puller": self.puller}
        if self.key:
            data["key"] = self.key
        return data


def parse_connection(name: str, data) -> PullerConnection:
    where = f"connections.{name}"
    if not SERVER_NAME.fullmatch(name) or len(name) > 64:
        raise ConfigError(f"{where}: a name is letters, digits and . _ - (it is part of URLs)")
    data = data if isinstance(data, dict) else {}
    link, puller = str(data.get("link") or "").strip(), str(data.get("puller") or "").strip()
    for key, value in (("link", link), ("puller", puller)):
        if not SERVER_NAME.fullmatch(value):
            raise ConfigError(f"{where}.{key}: {value!r} is not a name of letters, digits and . _ -")
    key = str(data.get("key") or "").strip()
    if key:
        from .pullcrypto import PullerCryptoError, parse_key  # it imports cryptography

        try:
            parse_key(key)
        except PullerCryptoError as exc:
            raise ConfigError(f"{where}.key: {exc}") from None
    return PullerConnection(name, link, puller, key)


def load_connections(path: Path) -> dict[str, PullerConnection]:
    """The connections file; none yet is no connections."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    found = data.get("connections") or {}
    if not isinstance(found, dict):
        raise ConfigError(f"{path}: connections must be a mapping")
    try:
        return {str(k): parse_connection(str(k), v) for k, v in found.items()}
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def save_connections(path: Path, connections: dict[str, PullerConnection]) -> None:
    """Write the connections file atomically, readable by its owner only: it holds the keys."""
    text = yaml.safe_dump({"connections": {k: c.to_dict() for k, c in connections.items()}},
                          sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


# where the plugins published for download are listed (pluginstore.py)
DEFAULT_PLUGIN_INDEX = "https://www.omniasolutions.website/download/omniacli-plugins.json"


@dataclass
class PluginSource:
    """The index of the plugins published for download, and the public key
    their manifests are signed with (empty: none can be installed). Set in
    the main configuration, which only root writes: the root helper that
    installs a plugin reads the key from there (pluginstore.py)."""

    index: str = DEFAULT_PLUGIN_INDEX
    public_key: str = ""


def parse_plugin_source(data) -> PluginSource:
    data = data if isinstance(data, dict) else {}
    index = str(data.get("index") or DEFAULT_PLUGIN_INDEX).strip()
    parts = urlsplit(index)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"plugins.index: {index!r} is not an http(s) URL")
    key = str(data.get("public_key") or "").strip()
    if key:
        from .packagesign import SigningError, parse_public_key  # it imports cryptography

        try:
            parse_public_key(key)
        except SigningError as exc:
            raise ConfigError(f"plugins.public_key: {exc}") from None
    return PluginSource(index, key)


def parse_settings(data: dict, base_dir: Path = Path(".")) -> Settings:
    fixed = parse_auth(data.get("auth") or {})
    servers_file = Path(data.get("servers_file") or "servers.yaml")
    if not servers_file.is_absolute():
        servers_file = base_dir / servers_file
    # next to the servers file by default: a folder the service may write
    users_file = Path(data.get("users_file") or servers_file.parent / "users.yaml")
    if not users_file.is_absolute():
        users_file = base_dir / users_file
    links_file = Path(data.get("links_file") or servers_file.parent / "links.yaml")
    if not links_file.is_absolute():
        links_file = base_dir / links_file
    groups_file = Path(data.get("groups_file") or servers_file.parent / "groups.yaml")
    if not groups_file.is_absolute():
        groups_file = base_dir / groups_file
    schedules_file = Path(data.get("schedules_file") or servers_file.parent / "schedules.yaml")
    if not schedules_file.is_absolute():
        schedules_file = base_dir / schedules_file
    options_file = Path(data.get("options_file") or servers_file.parent / "options.yaml")
    if not options_file.is_absolute():
        options_file = base_dir / options_file
    pullers_file = Path(data.get("pullers_file") or servers_file.parent / "pullers.yaml")
    if not pullers_file.is_absolute():
        pullers_file = base_dir / pullers_file
    publications_file = Path(data.get("publications_file") or servers_file.parent / "publications.yaml")
    if not publications_file.is_absolute():
        publications_file = base_dir / publications_file
    connections_file = Path(data.get("connections_file") or servers_file.parent / "connections.yaml")
    if not connections_file.is_absolute():
        connections_file = base_dir / connections_file
    scripts_dir = Path(data.get("scripts_dir") or servers_file.parent / "scripts")
    if not scripts_dir.is_absolute():
        scripts_dir = base_dir / scripts_dir
    workspaces_file = Path(data.get("workspaces_file") or servers_file.parent / "workspaces.yaml")
    if not workspaces_file.is_absolute():
        workspaces_file = base_dir / workspaces_file
    try:
        storage_roots, storage_error = parse_storage_roots(data.get("workspaces")), ""
    except StorageListError as exc:
        storage_roots, storage_error = {}, str(exc)
    jobs_dir = Path(_require(data, "jobs_dir", "root"))
    settings = Settings(
        users={},
        backup_dir=Path(_require(data, "backup_dir", "root")),
        jobs_dir=jobs_dir,
        servers_file=servers_file,
        servers=load_servers(servers_file, logs_dir_of(jobs_dir)),
        users_file=users_file,
        links_file=links_file,
        link_targets=load_links(links_file),
        groups_file=groups_file,
        groups=load_groups(groups_file),
        schedules_file=schedules_file,
        scripts_dir=scripts_dir,
        options_file=options_file,
        options=load_options(options_file),
        pullers_file=pullers_file,
        pullers=load_pullers(pullers_file),
        publications_file=publications_file,
        publications=load_publications(publications_file),
        connections_file=connections_file,
        connections=load_connections(connections_file),
        plugin_source=parse_plugin_source(data.get("plugins")),
        workspaces_file=workspaces_file,
        workspaces=load_workspaces(workspaces_file, storage_roots),
        credentials_file=servers_file.parent / "credentials.yaml",
        vm_passwords_file=servers_file.parent / "vm_passwords.yaml",
        virtual_machines_file=servers_file.parent / "virtual_machines.yaml",
        builds_file=servers_file.parent / "builds.yaml",
        uploads_file=servers_file.parent / "uploads.yaml",
        builds_dir=base_dir / data["builds_dir"] if data.get("builds_dir") else jobs_dir.parent / "builds",
        builds_letter=parse_builds_letter(data.get("builds_letter")),
        builds_local=parse_builds_local(data.get("builds_local")),
        vm_shares_file=servers_file.parent / "vm_shares.yaml",
        vm_storages_file=servers_file.parent / "vm_storages.yaml",
        storage_roots=storage_roots,
        storage_error=storage_error,
        machine=parse_machine(data.get("machine"), os.environ.get("OMNIACLI_USER")),
        fixed=fixed,
    )
    settings.set_web_access(load_access(users_file))
    return settings


def parse_builds_letter(value) -> str:
    letter = str(value or "W").strip().rstrip(":").upper()
    if len(letter) != 1 or letter not in "DEFGHIJKLMNOPQRSTUVWXYZ":
        raise ConfigError(f"builds_letter: a drive letter from D to Z, not {value!r}")
    return letter


def parse_builds_local(value) -> str:
    folder = str(value or "C:\\omniacli").strip().rstrip("\\")
    if not re.fullmatch(r"[C-Zc-z]:(\\[A-Za-z0-9._ -]+)+", folder) or ".." in folder:
        raise ConfigError(f"builds_local: a folder of a Windows machine (C:\\omniacli), not {value!r}")
    return folder


def logs_dir_of(jobs_dir: Path) -> Path:
    """The logs of the instances OmniaCLI starts itself: next to the jobs."""
    return jobs_dir.parent / "logs"


def load_settings(path: str | Path) -> Settings:
    path = Path(path)
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    return parse_settings(data, base_dir=path.parent)
