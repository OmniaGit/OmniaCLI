# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The contract between OmniaCLI and its plugins.

A plugin adds a type of server (Odoo, an API, nginx...). It is a Python
package that declares, in its pyproject.toml, an entry point of the group
"omniacli.plugins" naming a subclass of ServicePlugin:

    [project.entry-points."omniacli.plugins"]
    odoo = "omniacli_odoo:OdooPlugin"

A plugin imports from OmniaCLI only this module: what is here is what
OmniaCLI keeps working across its versions for a given PLUGIN_API.

The core does, for every type, what is common: the git repositories (pull,
pending commits, merge of test into production), the service (restart, start,
stop of a systemd or init.d service, of a Docker Compose project for a type
that runs in one (has_compose), or a process OmniaCLI starts itself), the
jobs, the auto update, the log page, the users and the links. The plugin does
what only its type knows: its own settings of an instance, its checks, what
follows a pull, the backup, and the command of the process OmniaCLI starts.

A plugin may also give: the fields of its settings in the server form
(fields), buttons of its own on the server page (actions), routes of its own
under /x/<plugin>/ (router, with templates and static files of its own),
its part of what the MCP tool dev_setup tells (dev_setup), the instances
of its type it finds on the machine (discover), and, for a type that runs in
Docker Compose (has_compose), the service whose output is its log
(log_service).
"""

from __future__ import annotations

import inspect
import os
import re
import sys
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Union

from . import ops as _ops
from . import sqldump as _sqldump
from .composehelper import TOOLS as COMPOSE_TOOLS
from .config import ROLES, SERVER_NAME, USER_NAME, ConfigError, Instance, Repository, Server
from .jobs import Job, JobFailed
from .virtualmachines import Backup, Command, VirtualMachine

# the version of this contract; a plugin declares the one it was written for
PLUGIN_API = 1
ENTRY_POINT_GROUP = "omniacli.plugins"
# the types of virtual machine (VmType): a contract of their own, with its
# own version, found by their own entry point group
VM_TYPE_API = 1
VM_ENTRY_POINT_GROUP = "omniacli.vm_types"

# what a plugin may run its programs with: output to the job, quietly, as
# another user, and the environment OmniaCLI runs programs with
run = _ops.run
capture = _ops.capture
as_user = _ops.as_user
# restart, start and stop an instance as the core does (its service, or the
# process it starts; start and stop: systemd or process only)
restart = _ops.restart
# a backup into the instance's backup folder, with what the last backup
# dialog chose for the fields a caller does not give (backup_into)
backup_into = _ops.backup_into
start = _ops.start
stop = _ops.stop
service_state = _ops.service_state
# a plain SQL dump of pg_dump, for a plugin with restores_sql: whether a
# backup's name is one, and why a file is not one (None: it is)
is_sql_dump = _sqldump.is_dump_name
sql_dump_problem = _sqldump.problem

__all__ = [
    "PLUGIN_API", "ENTRY_POINT_GROUP", "ServicePlugin", "Check", "ERROR", "WARNING",
    "ConfigError", "Instance", "Repository", "Server", "Job", "JobFailed",
    "run", "capture", "as_user", "backup_into", "restart", "start", "stop", "service_state", "base_env", "system_user",
    "ROLES", "SERVER_NAME", "USER_NAME", "Field", "FormButton", "Action", "ActionRefused", "Host",
    "Discovered", "COMPOSE_TOOLS", "is_sql_dump", "sql_dump_problem",
    "DEMO_ODOO_MAJORS", "odoo_demo_option", "check_unknown_odoo_modules",
    "VM_TYPE_API", "VM_ENTRY_POINT_GROUP", "VmType", "VmState", "VmUsage", "VmHost", "VmShare", "VM_STATES", "VirtualMachine",
    "Backup", "Command",
]


def base_env() -> dict:
    """The environment of the programs OmniaCLI runs (read at every call:
    it is not a copy taken when the plugin was imported)."""
    return _ops._ENV


def system_user() -> str:
    """The system user OmniaCLI runs as: the one a sudoers line names."""
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        return os.environ.get("USER", "omniacli")


# the Odoo versions whose database a demo server makes again from nothing,
# natively or in Docker (their demo options and drop functions checked
# 2026-12-09)
DEMO_ODOO_MAJORS = (18, 19, 20)
# what Odoo writes, and then exits 0, for a module it does not know (the
# same in Odoo 18, 19 and 20, odoo/modules/loading.py)
_UNKNOWN_MODULES = "invalid module names, ignored: "


def odoo_demo_option(major: int, demo_data: bool) -> str:
    """The option of a new Odoo database's demo data. Odoo 18 loads them
    unless --without-demo names modules: empty, they are loaded; Odoo 19 and
    20 load none unless --with-demo. Either wins over the config file
    (checked 2026-12-09 with their own parse_config and a config file saying
    the opposite)."""
    if major <= 18:
        return "--without-demo=" if demo_data else "--without-demo=all"
    return "--with-demo" if demo_data else "--without-demo"


def check_unknown_odoo_modules(job: Job, first_line: int) -> None:
    """JobFailed when the job's log from first_line on has Odoo's warning
    about modules it does not know (odoo -i ignores them and exits 0)."""
    for line in job.lines[first_line:]:
        if _UNKNOWN_MODULES in line:
            ignored = line.split(_UNKNOWN_MODULES, 1)[1].strip()
            raise JobFailed(f"Odoo does not know the modules {ignored}: they are not installed")


ERROR, WARNING = "error", "warning"


@dataclass
class Check:
    """One line of the report of Test & activate. target: the instance's
    role (production, test) or "server"; a failed check of level error
    keeps the server a draft, a warning does not."""

    target: str
    name: str
    ok: bool
    detail: str
    level: str = ERROR

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Discovered:
    """An instance found on this machine (discover): what the Discover page
    shows and, once given a server name and a role, saves as a draft.
    key: what tells it from the others (its config file); name: the server
    name proposed; instance: its mapping as in the servers file (it may be
    incomplete: the draft then says what is missing); facts: (label, value)
    shown; notes: what could not be found and what to do; known: the
    instance of OmniaCLI already using it ("server/role"); skip: why it
    cannot be added (in a container...), None when it can."""

    key: str
    label: str
    name: str
    instance: dict
    facts: list
    notes: list
    known: str | None = None
    skip: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


# --- the server form ------------------------------------------------------

FIELD_KINDS = ("text", "path", "number", "checkbox", "select", "checklist")
# the keys of an instance's mapping that the core reads: no field may take them
CORE_KEYS = ("repositories", "restart", "log_file", "run_as", "from_link", "auto_update", "status",
             "type", "claude_dir")
ROLE_NAMES = ("user", "developer", "admin")


@dataclass
class FormButton:
    """A button next to a field of the server form. It posts, as JSON
    {"name", "role", "values"}, what is typed in the form for the instance
    (saved or not; values has the plugin's fields, run_as and the repositories)
    to the plugin's route /x/<plugin>/<route>. The route answers either
    {"job": id}, whose page opens in a new tab, or {"fill": {key: value},
    "repositories": [...], "notes": [...]}, which the form takes (any of the
    three may be missing). It shows only while its field has a value."""

    label: str
    route: str
    title: str = ""
    # a question asked first; {key} is replaced by the form's value of key
    confirm: str = ""
    # False: shown also while its field is empty
    only_with_value: bool = True


@dataclass
class Field:
    """One setting of an instance: a key of its mapping in the servers file,
    shown in the server form and on the server page."""

    key: str
    label: str
    kind: str = "text"  # one of FIELD_KINDS; path: text shown in monospace
    default: Any = None
    # the form keeps an instance without a value of any required field a
    # draft (parse_options says what is missing)
    required: bool = False
    placeholder: str = ""
    help: str = ""
    choices: tuple = ()  # select: ((value, label), ...)
    # only with these restart types (empty: with any); disabled with the others
    restart_types: tuple = ()
    # placeholder while it is disabled
    disabled_placeholder: str = ""
    buttons: tuple = ()  # FormButton
    # backup_fields only: shown while the checkbox of this key is ticked
    shown_with: str = ""
    # checklist only: the number field (megabytes) under which a row is not
    # ticked by default (backup_choices gives each row its size)
    threshold: str = ""


# --- the buttons of the server page ------------------------------------------


class ActionRefused(Exception):
    """An action's parameters cannot be used: the caller gets the message (400)."""


Text = Union[str, Callable[..., str]]


@dataclass
class Action:
    """A button of the plugin on the server page. The core checks the
    caller's role, starts run as a job of the instance (or of every instance
    of the server: scope "server") and shows it; a job running on the
    instance waits, as every job does.

    run(job, target, params): target is the Instance (or the Server),
    params what prepare returned. It is posted to
    /servers/<server>/<role>/x/<plugin>/<id> (scope server:
    /servers/<server>/x/<plugin>/<id>) as a form or as JSON."""

    id: str
    label: str
    run: Callable
    # buttons with the same group stand together; the core's groups are
    # "service", "git" and "backup": an action may join them
    group: str = ""
    icon: str = ""  # an icon of the core: start stop restart github backup download python
    role: str = "developer"
    scope: str = "instance"
    tooltip: str = ""
    # a question before it runs; a callable gets the target
    confirm: Text = ""
    # the job's title; a callable gets (target, params); default: "<label> <key>"
    title: Text = ""
    # asked in a dialog of the core before it runs
    params: tuple = ()  # Field
    # check and complete the parameters: prepare(target, params) -> params;
    # raise ActionRefused when they cannot be used
    prepare: Callable | None = None
    # a template of the plugin (under its templates_dir) drawn once on the
    # server page: it opens its own dialog for the buttons of this action
    # (data-action="<plugin>.<id>", data-url, data-key, data-info: the
    # plugin's describe of the instance as JSON) and posts JSON to data-url,
    # which answers {"job": id}
    dialog: str = ""
    # whether the action applies to target (its button shows, it may run);
    # None: always
    available: Callable | None = None

    def applies_to(self, target) -> bool:
        return self.available is None or bool(self.available(target))

    def title_of(self, target, params: dict) -> str:
        if callable(self.title):
            return self.title(target, params)
        return self.title or f"{self.label} {getattr(target, 'key', getattr(target, 'name', ''))}"

    def confirm_of(self, target) -> str:
        return self.confirm(target) if callable(self.confirm) else self.confirm


# --- what the core gives the plugin's routes --------------------------------


class Host(ABC):
    """What OmniaCLI gives the plugin's router. Every route of the router
    needs a login (the core checks it); a route that needs more depends on
    needs(role)."""

    @abstractmethod
    def needs(self, role: str) -> Callable:
        """A FastAPI dependency, to use as Depends(host.needs(role)): the
        caller, refused (403) unless its role reaches role (user, developer,
        admin). The caller has name, role and can(role)."""

    @abstractmethod
    def instance(self, server: str, role: str) -> Instance:
        """An instance of a live server of the plugin's type; 404 otherwise."""

    @abstractmethod
    def submit(self, request, title: str, keys: list[str], action: Callable) -> Job:
        """Start action(job) as a job of the instances keys, by the caller."""

    @abstractmethod
    def backup_folder(self, instance: Instance) -> Path:
        """The folder of the instance's backups (the core's backup writes
        there, the server page lists them); it may not exist yet."""

    @abstractmethod
    def render(self, request, template: str, context: dict) -> Any:
        """A template of the plugin (its name under templates_dir), which may
        extend the core's base.html."""


class ServicePlugin(ABC):
    """A type of server. OmniaCLI makes one object of the class, without
    arguments, and calls it for every instance of that type.

    The settings of an instance are one mapping in the servers file: the core
    reads its own keys (repositories, restart, log_file, run_as, auto_update)
    and gives the plugin the whole mapping, of which it reads its own keys
    (parse_options). What parse_options returns is kept as instance.options.
    """

    # the type, as servers.yaml names it ("type: odoo"): lower case letters,
    # digits and _, at most 32
    name: str = ""
    # the name shown to people ("Odoo")
    label: str = ""
    # the PLUGIN_API this plugin was written for
    api_version: int = 0
    # True: restore() also takes a plain SQL dump (pg_dump --format=plain,
    # its name ends in .sql, sqldump.py), besides a backup zip
    restores_sql: bool = False
    # True: recreate_database makes an instance's database again from
    # nothing, and the type's servers may be demo servers (stage demo)
    has_demo_database: bool = False

    # --- what every plugin does ----------------------------------------

    @abstractmethod
    def parse_options(self, data: dict, where: str, restart_type: str) -> Any:
        """The plugin's settings of an instance, read from its mapping in the
        servers file. where: the place to name in a ConfigError
        ("servers.<name>.<role>"); restart_type: systemd, initd or process."""

    @abstractmethod
    def options_to_dict(self, options: Any) -> dict:
        """The settings back as the mapping parse_options reads (servers file)."""

    @abstractmethod
    async def checks(self, instance: Instance) -> list[Check]:
        """The plugin's checks of an instance for Test & activate (the core
        checks the log, the repositories and the service)."""

    @abstractmethod
    async def after_pull(self, job: Job, instance: Instance) -> None:
        """What follows a pull, before the restart (Odoo: the module update).
        Raise JobFailed to stop the deployment."""

    # --- what a plugin may do: the core offers it only if it is defined ---

    def server_checks(self, production: Instance, test: Instance) -> list[Check]:
        """Checks of a server having both instances (target "server")."""
        return []

    async def backup(self, job: Job, instance: Instance, dest_dir: Path, options: dict | None = None) -> Path:
        """Back up the instance into dest_dir (it exists), return the file.
        options: the values of backup_fields; None or a key left out: its
        default (the backup before a merge passes none). A checklist's value
        is the list of the values ticked, None when nobody chose (the
        plugin's own default; the core gives the choice of the last backup
        dialog when there is one, see backup_into)."""
        raise JobFailed(f"{self.label} has no backup")

    def backup_fields(self) -> list[Field]:
        """What may be chosen for a backup (checkbox, text, number or
        checklist), given as options. A checkbox not posted is off: its off
        must be the backup made without any choice. Only the backup dialog
        shows the fields that are not checkboxes; the other ways to back up
        (a copy from a link, a schedule, MCP) take their values from the
        last backup dialog of the instance."""
        return []

    async def backup_choices(self, instance: Instance, key: str) -> dict:
        """The rows the backup dialog offers for the checklist field key:
        {"rows": [{"value", "label", "size" (bytes), "detail"}], "total":
        bytes or None, "total_label"}. With a total (what the rows are part
        of, the database's size) the dialog shows it, the size of the rows
        ticked and what is left, an estimate of the backup. Raise JobFailed
        when they cannot be found."""
        raise JobFailed(f"{self.label} has no choices for {key}")

    async def backup_estimate(self, instance: Instance) -> dict:
        """What a backup of the instance would hold, before it is made, for
        the preview of the dialogs: {"database": bytes on disk, "files":
        bytes or None, "files_off": the checkbox that leaves the files out,
        "list": the checklist whose ticked rows are left out of the
        database, "list_on": its checkbox, "lists": {key: rows as
        backup_choices}}. The dump of a database is taken as its size on
        disk plus once more its binary rows not left out (written in hex).
        Raise JobFailed when it cannot be told."""
        raise JobFailed(f"{self.label} has no estimate of a backup")

    async def storage_sizes(self, instance: Instance) -> dict:
        """What the instance takes on disk now, for its page (has_sizes):
        {"database": bytes, "files": bytes or None (no files of its own),
        "file_count": int or None}. Read without reading the data: it may
        run every few minutes. Raise JobFailed when it cannot be told."""
        raise JobFailed(f"{self.label} does not tell its sizes")

    async def restore_room(self, instance: Instance) -> dict:
        """Where a restore into the instance writes, for the room check of
        the dialogs: {"paths": {"database": folder or None (not known),
        "files": folder, "temp": folder where the backup is unpacked},
        "freed": {"database": bytes, "files": bytes the restore drops
        first}, "notes": [text]}. The core adds the instance's backup
        folder (the zip) and places each path on its disk. Raise JobFailed
        when it cannot be told."""
        raise JobFailed(f"{self.label} has no room check of a restore")

    async def recreate_database(self, job: Job, instance: Instance, modules: list[str], demo_data: bool,
                                language: str) -> None:
        """A demo server's database made again from nothing (has_demo_database):
        stop the instance, drop its database and its files, make a new one with
        modules installed, with the type's demo data or without, in language
        (empty: the type's default), start the instance. Raise
        JobFailed when it cannot be done."""
        raise NotImplementedError

    async def restore(self, job: Job, instance: Instance, backup_zip: Path, options: dict) -> None:
        """Load a file of backup (made here or by a linked instance) into the
        instance, whose data it replaces. options: the values of
        restore_fields. Raise JobFailed before touching anything when the
        file does not fit the instance. With restores_sql the file may be a
        plain SQL dump (its name ends in .sql)."""
        raise JobFailed(f"{self.label} has no restore")

    def restore_fields(self) -> list[Field]:
        """What is asked before a restore (checkbox or text), given as options."""
        return []

    def backup_problem(self, backup_zip: Path) -> str | None:
        """Why this file, chosen by a person or come from another machine,
        cannot be restored into an instance of this type: asked before
        anything is touched, a restore drops the database first. None: it fits."""
        return None

    async def before_start(self, instance: Instance) -> None:
        """Called before every start and restart of the instance: raise
        JobFailed when it has nothing to run on (Odoo: no database yet)."""

    def process_command(self, instance: Instance) -> tuple[list[str], Path]:
        """(command, working directory) of the process OmniaCLI starts itself
        (restart type process). Its output goes to the instance's log."""
        raise JobFailed(f"{self.label} cannot be started by OmniaCLI")

    def process_config(self, instance: Instance) -> Path | None:
        """The config file the instance's processes are started with (-c or
        --config <file>): how OmniaCLI finds them, to stop them and measure
        them. None: they cannot be found."""
        return None

    def web_port(self, instance: Instance) -> int | None:
        """The port of the instance's web interface (the Dashboard's link)."""
        return None

    def tunnel_address(self, instance: Instance, path: str) -> tuple[str, int] | None:
        """Where a tunnel's connection goes, from the path of its first
        request: (host, port) on this machine. By default the web port on
        127.0.0.1; None: the instance cannot be reached by a tunnel."""
        port = self.web_port(instance)
        return ("127.0.0.1", port) if port else None

    def search_text(self, instance: Instance) -> list[str]:
        """Words the Dashboard's filter finds the instance by."""
        return []

    def describe(self, instance: Instance) -> dict:
        """What a linked instance and the MCP clients are told of the
        instance besides the core's fields (JSON values)."""
        return {}

    def disk_paths(self, instance: Instance) -> list[tuple[str, str]]:
        """[(what, path)] the instance writes to, for the disks panel."""
        return []

    def db_shell(self, instance: Instance) -> tuple[str, dict] | None:
        """The database client of the instance's psql page: the command the
        login shell runs (found by its PATH) and the environment it gets.
        None: the instance has no database shell."""
        return None

    def db_shell_as_service(self, instance: Instance) -> bool:
        """Whether that client runs as OmniaCLI's own user: its \\! is then a
        shell of that user, so a server does not open it. A plugin says False
        only when it runs as somebody else."""
        return True

    def app_shell(self, instance: Instance) -> tuple[str, str, dict] | None:
        """The application's own console, on a page like psql's (Odoo:
        odoo-bin shell): (the name of its button, the command the login shell
        runs, found by its PATH, the environment it gets). None: the instance
        has none."""
        return None

    def app_shell_as_service(self, instance: Instance) -> bool:
        """Whether that console runs as OmniaCLI's own user: it runs any code
        as that user, so a server does not open it. A plugin says False only
        when it runs as somebody else."""
        return True

    def own_user_code(self, instance: Instance) -> str | None:
        """On a server, what of the instance's code runs as OmniaCLI's own
        user and how to avoid it (a warning of the checks). None: nothing
        known."""
        return None

    def script_runner(self, instance: Instance) -> tuple[Path, str | None, dict]:
        """How a scheduled action runs a Python script on the instance: the
        python, the system user (None: OmniaCLI's own, no sudo) and the
        environment. By default OmniaCLI's python, as OmniaCLI's user."""
        return Path(sys.executable), None, base_env()

    def script_env(self, instance: Instance) -> dict:
        """OMNIACLI_* variables the script gets besides the core's
        (OMNIACLI_SERVER, OMNIACLI_ROLE, OMNIACLI_REPOSITORIES)."""
        return {}

    def self_test(self) -> list[str]:
        """Problems that keep the plugin from working here; any disables it."""
        return []

    def fields(self) -> list[Field]:
        """The plugin's settings of an instance, as the server form shows
        them (parse_options reads them)."""
        return []

    def actions(self) -> list[Action]:
        """The plugin's buttons on the server page."""
        return []

    def router(self, host: Host) -> Any:
        """A FastAPI APIRouter, served under /x/<plugin>/; None: no routes."""
        return None

    def templates_dir(self) -> Path | None:
        """The folder of the plugin's templates (dialog, render)."""
        return None

    def static_dir(self) -> Path | None:
        """The folder of files served at /x/<plugin>/static/ (login needed)."""
        return None

    async def dev_setup(self, instance: Instance, repositories: list[dict]) -> dict:
        """What the MCP tool dev_setup tells of the instance besides the
        core's (repositories: remote URL, branch, commit; backups). It may
        add keys to the dicts of repositories."""
        return {}

    async def discover(self, known: list[Instance]) -> list[Discovered]:
        """The instances of the type that run, or are set up, on this
        machine (Discover page of the Servers). known: the instances
        OmniaCLI already has, to mark those it finds again."""
        return []

    # what the MCP clients are told of the type (the server's instructions)
    mcp_help: str = ""

    # --- what the core asks ---------------------------------------------

    @property
    def has_backup(self) -> bool:
        return type(self).backup is not ServicePlugin.backup

    @property
    def has_process(self) -> bool:
        return type(self).process_command is not ServicePlugin.process_command

    def log_service(self, instance: Instance) -> str | None:
        """With restart type compose: the compose service whose output is
        the instance's log (docker compose logs, through the helper); None:
        no log."""
        return None

    @property
    def has_compose(self) -> bool:
        """True: the type runs in a Docker Compose project, and its
        instances may have restart type compose (the service is the
        project's folder)."""
        return False

    @property
    def has_restore(self) -> bool:
        return type(self).restore is not ServicePlugin.restore

    @property
    def has_sizes(self) -> bool:
        return type(self).storage_sizes is not ServicePlugin.storage_sizes


# the methods a plugin must write as async def
async def restore_fetched(job: Job, instance: Instance, backup_zip: Path, options: dict) -> None:
    """The restore of a backup downloaded from another machine: what came may
    not be a backup, and is refused with the instance and its database intact.
    The backups made here are not checked again."""
    problem = instance.plugin.backup_problem(backup_zip)
    if problem:
        raise JobFailed(f"{problem}: nothing restored, {instance.key} not touched")
    await instance.plugin.restore(job, instance, backup_zip, options)


ASYNC_METHODS = ("checks", "after_pull", "backup", "backup_choices", "backup_estimate", "restore_room", "restore",
                 "recreate_database", "before_start", "dev_setup", "discover")
_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def contract_problems(cls) -> list[str]:
    """What keeps cls from being a plugin of this contract; empty when it is one."""
    if not (inspect.isclass(cls) and issubclass(cls, ServicePlugin)):
        return [f"{cls!r} is not a subclass of omniacli.plugin_api.ServicePlugin"]
    problems = []
    missing = sorted(getattr(cls, "__abstractmethods__", ()))
    if missing:
        problems.append(f"does not implement {', '.join(missing)}")
    if cls.api_version != PLUGIN_API:
        problems.append(f"written for plugin API {cls.api_version!r}, this OmniaCLI has {PLUGIN_API}")
    for method in ASYNC_METHODS:
        if not inspect.iscoroutinefunction(getattr(cls, method)):
            problems.append(f"{method} must be async def")
    return problems


def parts_problems(plugin: ServicePlugin) -> list[str]:
    """What is wrong in the fields and actions of a plugin made from a class
    that passed contract_problems."""
    problems = []
    keys = set()
    for f in plugin.fields():
        if not isinstance(f, Field):
            problems.append(f"field {f!r} is not a plugin_api.Field")
            continue
        if f.key in CORE_KEYS:
            problems.append(f"field {f.key} is a key of the core")
        if f.key in keys:
            problems.append(f"field {f.key} given twice")
        if f.kind not in FIELD_KINDS:
            problems.append(f"field {f.key}: kind {f.kind!r} is not one of {', '.join(FIELD_KINDS)}")
        keys.add(f.key)
    ids = set()
    templates = plugin.templates_dir()
    for a in plugin.actions():
        if not isinstance(a, Action):
            problems.append(f"action {a!r} is not a plugin_api.Action")
            continue
        if not _ID.fullmatch(a.id) or a.id in ids:
            problems.append(f"action id {a.id!r} is not unique lower case letters, digits, _ and -")
        ids.add(a.id)
        if not inspect.iscoroutinefunction(a.run):
            problems.append(f"action {a.id}: run must be async def")
        if a.role not in ROLE_NAMES:
            problems.append(f"action {a.id}: role {a.role!r} is not one of {', '.join(ROLE_NAMES)}")
        if a.scope not in ("instance", "server"):
            problems.append(f"action {a.id}: scope must be instance or server")
        if a.dialog and (templates is None or not (Path(templates) / a.dialog).is_file()):
            problems.append(f"action {a.id}: no template {a.dialog} in the plugin's templates_dir")
        if a.dialog and a.params:
            problems.append(f"action {a.id}: a dialog of its own or params, not both")
    backup_kinds = ("checkbox", "text", "number", "checklist")
    for what, fields, kinds in (("backup", plugin.backup_fields(), backup_kinds),
                                ("restore", plugin.restore_fields(), ("checkbox", "text"))):
        keys = {f.key: f.kind for f in fields if isinstance(f, Field)}
        for f in fields:
            if not isinstance(f, Field) or f.kind not in kinds:
                problems.append(f"{what} field {f!r} is not a plugin_api.Field of kind {', '.join(kinds)}")
                continue
            if f.shown_with and keys.get(f.shown_with) != "checkbox":
                problems.append(f"{what} field {f.key}: shown_with {f.shown_with!r} is not a checkbox of its fields")
            if f.threshold and (f.kind != "checklist" or keys.get(f.threshold) != "number"):
                problems.append(f"{what} field {f.key}: threshold is a number field of its fields, "
                                "for a checklist")
    return problems


# --- the types of virtual machine (virtualmachines.py) -----------------------

# the states a type reports, whatever its own words: stopped (and may be
# started), running, a change under way, paused, missing (the machine the
# settings name does not exist), unknown (it cannot be read now)
VM_STATES = ("stopped", "starting", "running", "stopping", "paused", "missing", "unknown")


@dataclass
class VmState:
    state: str  # one of VM_STATES
    # the type's own words, shown next to it ("saved", "aborted", an error)
    detail: str = ""
    # it takes commands now (running, and its guest answers)
    ready: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class VmUsage:
    """What a running machine uses now, for its row on the Dashboard."""

    # percent of the whole CPU of the computer it runs on (all its cores)
    cpu: float | None = None
    # bytes received and sent by its network adapters since it started:
    # counters, the core makes rates of them
    rx_bytes: int | None = None
    tx_bytes: int | None = None
    # the memory it takes, and the memory it was given, in bytes
    memory: int | None = None
    memory_total: int | None = None


@dataclass(frozen=True)
class VmShare:
    """A shared space of OmniaCLI as a machine gets it (vmshares.py): its
    name, its folder on this computer, its drive letter ("" none), and
    whether it only reads it."""
    name: str
    path: str
    letter: str = ""
    readonly: bool = False


class VmHost(ABC):
    """What OmniaCLI gives a type of virtual machine that runs commands."""

    @abstractmethod
    def credentials(self, key: str) -> dict | None:
        """The account saved for key (the type's credentials_key): {user,
        password}; None when none is saved."""

    @property
    @abstractmethod
    def private_dir(self) -> Path:
        """A folder readable by OmniaCLI's user only, for the files a
        command needs for a moment (a password file); the type removes
        what it puts there."""

    @property
    def builds_dir(self) -> Path | None:
        """The recipes' builds' folder of OmniaCLI (its vm folder is what a
        build machine sees), for a type that mounts it itself; None: none."""
        return None


class VmType(ABC):
    """A type of virtual machine: a VirtualBox VM, a Docker container... A
    package declares it with an entry point of the group
    "omniacli.vm_types"; OmniaCLI makes one object of the class, without
    arguments, and calls it for every machine of that type.

    start, shutdown, restart and poweroff run in a job of the machine (its
    log, its stop) and return when done: start when the machine takes
    commands, shutdown and poweroff when it is stopped; JobFailed with the
    reason otherwise."""

    # the type, as virtual_machines.yaml names it: lower case letters,
    # digits and _, at most 32
    name: str = ""
    # the name shown to people
    label: str = ""
    # the VM_TYPE_API this type was written for
    api_version: int = 0
    # True: its commands run as an account of the machine, whose user and
    # password the machine form asks (kept by OmniaCLI, readable by its
    # owner only, under credentials_key); default_user fills the form
    uses_credentials: bool = False
    default_user: str = ""

    def available(self) -> str | None:
        """Why no machine of this type can be used on this computer (a
        program missing); None: they can."""
        return None

    @abstractmethod
    def parse_options(self, data: dict, where: str) -> Any:
        """The type's own settings of a machine, from its whole mapping
        (the core's keys are type, label, backup); ConfigError when they
        cannot be used, its message starting with where."""

    def options_to_dict(self, options: Any) -> dict:
        """The type's keys as the file keeps them (parse_options again
        gives the same options)."""
        return dict(options) if isinstance(options, dict) else {}

    def fields(self) -> list[Field]:
        """The type's settings in the machine form (their keys: those of
        parse_options)."""
        return []

    def lock_keys(self, vm: VirtualMachine) -> list[str]:
        """More job keys of the machine besides its own (vm/<name>): what
        else its jobs must not run beside (the same VM under another
        page)."""
        return []

    def describe(self, vm: VirtualMachine) -> str:
        """One line on what the machine is, for its row."""
        return ""

    @abstractmethod
    async def state(self, vm: VirtualMachine) -> VmState:
        """Its state now; it never raises: what cannot be read is unknown."""

    @abstractmethod
    async def start(self, job: Job, vm: VirtualMachine) -> None:
        """Start it, and wait until it takes commands."""

    @abstractmethod
    async def shutdown(self, job: Job, vm: VirtualMachine, host: VmHost | None = None) -> None:
        """Ask it to shut down by itself, and wait until it is stopped.
        host: OmniaCLI's (always given by OmniaCLI), for a type that shuts
        its machine down from inside, with the account saved for it."""

    async def restart(self, job: Job, vm: VirtualMachine, host: VmHost | None = None) -> None:
        """Shut down (when it runs), then start."""
        now = await self.state(vm)
        if now.state in ("running", "paused", "starting"):
            await self.shutdown(job, vm, host)
        await self.start(job, vm)

    async def poweroff(self, job: Job, vm: VirtualMachine) -> None:
        """Stop it at once, as pulling the plug; can_poweroff says whether
        the type can."""
        raise JobFailed(f"A machine of type {self.name} cannot be powered off")

    @property
    def can_poweroff(self) -> bool:
        return type(self).poweroff is not VmType.poweroff

    async def run_command(self, job: Job, vm: VirtualMachine, host: VmHost, script: str, args: list[str],
                          timeout: float, env: dict[str, str] | None = None) -> None:
        """Run script (its full path in the machine) with args in the
        running machine, its output into the job; JobFailed when it cannot
        run or exits with an error. env: variables added to its environment.
        can_run_commands says whether the type can."""
        raise JobFailed(f"A machine of type {self.name} runs no commands")

    async def screen_command(self, vm: VirtualMachine) -> list[str]:
        """The program that shows the machine's screen and takes its mouse
        and keyboard, as vboxscreen.py says; can_show says whether the type
        has one."""
        raise JobFailed(f"A machine of type {self.name} shows no screen")

    @property
    def can_show(self) -> bool:
        return type(self).screen_command is not VmType.screen_command

    @property
    def can_run_commands(self) -> bool:
        return type(self).run_command is not VmType.run_command

    async def apply_shares(self, job: Job, vm: VirtualMachine, shares: list[VmShare]) -> None:
        """Attach exactly these shared spaces of OmniaCLI to the machine
        (each a folder of this computer, letter its drive letter in a Windows
        guest or ""), and detach those of OmniaCLI it no longer sees; the
        machine's other shares are left alone. OmniaCLI calls it on a
        stopped machine, before it starts it. can_share says whether the
        type can."""
        raise JobFailed(f"A machine of type {self.name} has no shared spaces")

    @property
    def can_share(self) -> bool:
        return type(self).apply_shares is not VmType.apply_shares

    async def credentials_key(self, vm: VirtualMachine) -> str:
        """Under which key its account is kept (a VirtualBox VM: its UUID,
        so that the VMs OmniaCLI made from a template need none typed)."""
        return f"machine:{vm.name}"

    async def usage(self, vm: VirtualMachine) -> VmUsage | None:
        """What it uses now; None: not running, or the type cannot say.
        Called every few seconds: it must be quick, and never raise."""
        return None

    async def disks(self, vm: VirtualMachine) -> list[dict]:
        """Its disks for the disk widget (_disk.html): {label, title, used,
        total}, bytes. Called about once a minute; never raises."""
        return []

    def self_test(self) -> list[str]:
        """What keeps the type from working at all; empty: nothing."""
        return []


VM_ASYNC_METHODS = ("state", "start", "shutdown", "restart", "poweroff", "usage", "disks", "run_command",
                    "credentials_key", "apply_shares")


def vm_type_problems(cls) -> list[str]:
    """What keeps cls from being a type of virtual machine; empty when it is one."""
    if not (inspect.isclass(cls) and issubclass(cls, VmType)):
        return [f"{cls!r} is not a subclass of omniacli.plugin_api.VmType"]
    problems = []
    missing = sorted(getattr(cls, "__abstractmethods__", ()))
    if missing:
        problems.append(f"does not implement {', '.join(missing)}")
    if cls.api_version != VM_TYPE_API:
        problems.append(f"written for VM type API {cls.api_version!r}, this OmniaCLI has {VM_TYPE_API}")
    for method in VM_ASYNC_METHODS:
        if not inspect.iscoroutinefunction(getattr(cls, method)):
            problems.append(f"{method} must be async def")
    return problems


def vm_parts_problems(vm_type: VmType) -> list[str]:
    """What is wrong in the fields of a type made from a class that passed
    vm_type_problems."""
    problems, keys = [], set()
    for f in vm_type.fields():
        if not isinstance(f, Field):
            problems.append(f"field {f!r} is not a plugin_api.Field")
            continue
        if f.key in ("type", "label", "backup"):
            problems.append(f"field {f.key} is a key of the core")
        if f.key in keys:
            problems.append(f"field {f.key} given twice")
        if f.kind not in ("text", "path", "number", "checkbox", "select"):
            problems.append(f"field {f.key}: kind {f.kind!r} is not text, path, number, checkbox or select")
        keys.add(f.key)
    return problems
