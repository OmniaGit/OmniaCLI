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
import json
import os
import re
import sys
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Union

from . import ops as _ops
from . import dumpinfo as _dumpinfo
from . import machinedb as _machinedb
from . import sqldump as _sqldump
from .composehelper import TOOLS as COMPOSE_TOOLS
from .config import ROLES, SERVER_NAME, USER_NAME, ConfigError, Instance, Repository, Server
from .jobs import Job, JobFailed

# the version of this contract; a plugin declares the one it was written for
PLUGIN_API = 1
ENTRY_POINT_GROUP = "omniacli.plugins"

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
# the backup before an update, when the instance asks for it (its option
# backup_before_update), into the folder given; the last few kept
backup_before_update = _ops.backup_before_update
start = _ops.start
stop = _ops.stop
service_state = _ops.service_state
# the containers of compose-helper state (docker compose ps -a --format json, both of its formats); None: unread
compose_containers = _ops.compose_containers
# a plain SQL dump of pg_dump, for a plugin with restores_sql: whether a
# backup's name is one, and why a file is not one (None: it is)
is_sql_dump = _sqldump.is_dump_name
sql_dump_problem = _sqldump.problem

__all__ = [
    "PLUGIN_API", "ENTRY_POINT_GROUP", "ServicePlugin", "Check", "ERROR", "WARNING",
    "ConfigError", "Instance", "Repository", "Server", "Job", "JobFailed",
    "run", "capture", "as_user", "backup_into", "backup_before_update", "restart", "start", "stop", "service_state", "compose_containers", "base_env", "system_user",
    "ROLES", "SERVER_NAME", "USER_NAME", "Field", "FormButton", "Action", "ActionRefused", "Host",
    "Discovered", "COMPOSE_TOOLS", "login_answer", "UPDATE_TOOLTIP",
    "is_sql_dump", "sql_dump_problem",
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

# the filestore of test in a copy of production (the action "copy-production", MCP's copy_production_to_test): the
# choices of the Docker type's dialog, shared with production (hard links), a copy of production's, none
COPY_FILESTORE_MODES = ("share", "copy", "none")


def copy_params(filestore: str) -> dict:
    """The parameters of the action "copy-production" for a filestore of COPY_FILESTORE_MODES, as every type of
    the core reads them: Docker's filestore, the Odoo (venv) type's share_filestore and no_filestore (a new
    backup of production). ActionRefused for another value."""
    mode = str(filestore or "").strip()
    if mode not in COPY_FILESTORE_MODES:
        raise ActionRefused(f"filestore: share, copy or none, not {mode!r}")
    return {"filestore": mode, "share_filestore": mode == "share", "no_filestore": mode == "none", "backup": ""}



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

    async def restore_room(self, instance: Instance) -> dict:
        """Where a restore into the instance writes, for the room check of
        the dialogs: {"paths": {"database": folder or None (not known),
        "files": folder, "temp": folder where the backup is unpacked},
        "freed": {"database": bytes, "files": bytes the restore drops
        first}, "notes": [text]}. The core adds the instance's backup
        folder (the zip) and places each path on its disk. Raise JobFailed
        when it cannot be told."""
        raise JobFailed(f"{self.label} has no room check of a restore")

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

    async def stop_serving(self, job: Job, instance: Instance) -> bool:
        """Called, the instance running, before an update moves its code and
        does what follows a pull: stop what serves its users when it would
        otherwise read the new code half moved (Odoo in a container that
        mounts the repositories: the old Python with the new views and
        files), keeping what the update needs (its database). True when it
        stopped it: the update starts the instance after, or again when it
        fails. Default: nothing stopped, the update restarts it after."""
        return False

    async def start_serving(self, job: Job, instance: Instance, wait: bool = True) -> None:
        """Called after an instance stop_serving stopped is started again
        (also when the update failed): what stop_serving put in front of its
        users taken away, once it answers (wait) or at once."""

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

    async def archive_files(self, job: Job, instance: Instance) -> list[tuple[str, bytes]]:
        """The files of the instance's configuration a full archive holds
        besides its backup and its repositories' code: [(name, content)]
        (its compose.yaml, odoo.conf, the Python packages installed...). Never
        a password file of the machine's."""
        return []

    @property
    def has_verify(self) -> bool:
        """Whether verify_backup tries a restore."""
        return False

    async def verify_backup(self, job: Job, instance: Instance, backup_zip: Path) -> dict:
        """The backup restored for a try into a database of its own, beside
        the instance and dropped after (the instance untouched): what it
        holds, {"modules", "users", "companies", "last"} (the newest record's
        time); JobFailed when it does not restore."""
        raise JobFailed(f"{self.label} cannot try a restore")

    async def summary(self, instance: Instance) -> dict:
        """What the instance's Environments tab says of it, besides its
        repositories: {"version": the Odoo running, "workers": a number or
        None, "odoo_repository": the repository of Odoo's own code (its
        commits are Odoo's updates), "image": {"name", "update": a newer one
        is published (None: unknown), "error"}}; any of them may be missing."""
        return {}

    def shell_paths(self, instance: Instance) -> list[dict]:
        """The paths and the shell commands of the instance, for whoever
        works on the machine over ssh (the page's Paths and shell commands):
        [{"label", "value", "kind": "path" or "command"}]."""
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

    async def login_session(self, instance: Instance, request: str) -> dict:
        """Log in as a user of the instance without the user's password
        (the Log in as button): request "users" answers {"users": [{"id",
        "login", "name", "internal", "admin"}]}, a user's id answers a new
        session of that user in the instance's own store, {"sid", "id",
        "login", "name", "home"} (home: the path the browser opens after);
        {"error": text} when it cannot. Only for a type that overrides it."""
        raise NotImplementedError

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
    def has_login(self) -> bool:
        return type(self).login_session is not ServicePlugin.login_session


# the answer of omniacli/odoo/login_session.py: its last line OMNIACLI-LOGIN <json>
LOGIN_MARK = "OMNIACLI-LOGIN "


def login_answer(code: int, out: str) -> dict:
    """What login_session.py answered, from the output of the command that
    ran it (Odoo's own lines before it); an error when there is none."""
    for line in reversed(out.splitlines()):
        if line.startswith(LOGIN_MARK):
            try:
                data = json.loads(line[len(LOGIN_MARK):])
            except ValueError:
                break
            if isinstance(data, dict):
                return data
            break
    tail = " | ".join(out.splitlines()[-5:])
    return {"error": f"no answer (exit code {code}): {tail}"[:500]}


def pip_lines(out: str) -> bytes:
    """What pip freeze printed, its packages only (not its warnings, which
    reach the same output)."""
    lines = [line for line in out.splitlines()
             if line.strip() and not line.startswith(("WARNING", "DEPRECATION", "ERROR", "  "))]
    return ("\n".join(lines) + "\n").encode()


# what a workspace instance was made from (workspacehelper.INSTANCE_FILE), and
# its key that says a staging's mail is caught in its project (MAIL_META)
INSTANCE_FILE = "instance.json"
MAIL_CAPTURE = "mail_capture"
# its key that says a neutralized copy (UX-019; workspacehelper.COPY_META)
COPY_META = "neutralized_copy"
# its key that says a copy made new from a backup by restore_new_instance (workspacehelper.RESTORED_META)
RESTORED_META = "restored_copy"


def _instance_meta(instance: Instance) -> dict:
    """The instance.json of a compose production, {} for anything else or when it cannot be read."""
    if instance.role != "production" or instance.restart.type != "compose":
        return {}
    try:
        meta = json.loads((Path(instance.restart.service).parent / INSTANCE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def catches_mail(instance: Instance) -> bool:
    """The instance is the production of a staging whose mail is caught in its
    compose project (UX-008 §5.3): its Odoo is given the project's mail
    service, and its database is neutralized whatever a restore was asked."""
    return _instance_meta(instance).get(MAIL_CAPTURE) is True


def neutralized_copy(instance: Instance) -> bool:
    """The instance is a neutralized copy (UX-019): restored from a backup,
    neutralized, no production; its database is neutralized whatever a
    restore was asked, so the mark and what it says stay true."""
    return _instance_meta(instance).get(COPY_META) is True


def restored_copy(instance: Instance) -> bool:
    """The instance is a neutralized copy made as a new instance from a
    backup (restore_new_instance): never a production restored neutralized,
    whose instance.json has COPY_META only."""
    meta = _instance_meta(instance)
    return meta.get(COPY_META) is True and meta.get(RESTORED_META) is True


def _instance_meta(instance: Instance) -> dict:
    """The instance.json of a workspace's instance (its template, what it was made with), {} for another."""
    if instance.restart.type != "compose":
        return {}
    try:
        meta = json.loads((Path(instance.restart.service).parent / INSTANCE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def instance_off(instance: Instance) -> dict[str, str]:
    """What the panel does not do for the instance's Odoo, {feature: why}, as its template said at its creation
    (stacktemplates.OFF_FEATURES; OpenERP 6.1's); {} for every other instance."""
    off = _instance_meta(instance).get("off")
    return {str(k): str(v) for k, v in off.items()} if isinstance(off, dict) else {}


# the path the monitor probes on an Odoo (a page every Odoo of 12 and later serves, without a session)
PROBE_PATH = "/web/login"


def probe_path(instance: Instance) -> str:
    """The path the monitor probes: the template's (OpenERP 6.1 has no /web/login), else PROBE_PATH."""
    probe = str(_instance_meta(instance).get("probe") or "")
    return probe if re.fullmatch(r"/[A-Za-z0-9/_.-]{0,99}", probe) else PROBE_PATH


def needs_vector(backup: Path) -> bool:
    """The dump makes the PostgreSQL extension vector (the ai module of Odoo Enterprise 19 installed in it)."""
    try:
        return _dumpinfo.VECTOR in _dumpinfo.extensions(Path(backup))
    except _dumpinfo.DumpError:
        return False


def vector_refusal(instance: Instance, backup: Path) -> str | None:
    """Why backup may not be restored into instance: its dump makes vector
    and the instance's PostgreSQL, one OmniaCLI made, has none. Odoo's restore
    goes past psql's errors: the tables of the ai module would be lost and
    the restore said a success. None: it may (no vector, or a database whose
    files do not say, which is not guessed)."""
    if instance.restart.type != "compose" or not needs_vector(backup):
        return None
    ready = _machinedb.vector_ready(Path(instance.restart.service), instance.role,
                                    str(getattr(instance.options, "db_service", "") or ""))
    if ready is not False:
        return None
    where = ("the Database tab of the machine" if getattr(instance.options, "db_service", "") == _machinedb.DB_SERVICE
             else f"Settings › Odoo Enterprise of {instance.server}")
    return (f"{Path(backup).name} uses the extension vector of PostgreSQL (the ai module of Odoo Enterprise), which "
            f"the PostgreSQL of {instance.key} does not have: restored, its tables of vectors would be lost. Nothing "
            f"restored, {instance.key} not touched: add it with Add pgvector to PostgreSQL… in {where}, then restore "
            "again")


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
                 "before_start", "stop_serving", "start_serving", "dev_setup", "discover", "login_session")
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


# what "Update modules" does, said on the button of every plugin that has it
UPDATE_TOOLTIP = ("Updates the Odoo modules in the database (odoo -u): the ones you name, or the changed ones "
                  "when none is named; a backup first when the instance asks it. It downloads no code.")
