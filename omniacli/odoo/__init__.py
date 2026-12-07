# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Odoo plugin: servers of type odoo.

It imports from OmniaCLI only omniacli.plugin_api, as a plugin of its own
package does.
"""

from __future__ import annotations

import asyncio
import configparser
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from ..plugin_api import (
    UPDATE_TOOLTIP,
    PLUGIN_API,
    ROLES,
    SERVER_NAME,
    USER_NAME,
    Action,
    ActionRefused,
    Check,
    ConfigError,
    Field,
    FormButton,
    Host,
    Instance,
    Job,
    JobFailed,
    Server,
    ServicePlugin,
    backup_before_update,
    backup_into,
    capture,
    pip_lines,
    is_sql_dump,
    restart,
    service_state,
    sql_dump_problem,
    start,
    stop,
)
from . import checks, discover, odooconf, ops

# a systemd unit's ActiveState of an Odoo that serves (or is about to)
RUNNING_STATES = ("active", "activating", "reloading")

# Odoo config options that are secrets or belong to the server's own layout:
# never given out by dev_setup
_PRIVATE = re.compile(r"passw|secret|token|key|^(db_host|db_port|db_user|data_dir|logfile|pidfile"
                      r"|addons_path|upgrade_path|pre_upgrade_scripts)$")

# the dialog of Renew expiration
_RENEW_PARAMS = (
    Field("days", "Days until it expires", kind="number", default=30, required=True,
          help="The new database.expiration_date: this many days from now"),
    Field("restart", "Restart after", kind="checkbox", default=True,
          help="A running Odoo reads the new values only after a restart"),
)

# a backup the copy of production may load: a zip of the production's folder
_BACKUP_NAME = re.compile(r"[A-Za-z0-9._-]+\.zip")

MCP_HELP = """Servers of type odoo: update_test also updates the changed modules before
the restart. dev_setup gives the Odoo and Python versions, the addons_path as
repository folders and the Odoo config options without secrets: clone every
repository at its branch, write an odoo.conf with those options and an
addons_path of the local clones. A backup zip holds the database dump and the
filestore: restore it with click-odoo-restoredb or Odoo's database manager."""


@dataclass
class OdooOptions:
    database: str
    odoo_config: Path
    # bin directory of the venv that runs this Odoo, where click-odoo-contrib
    # is installed (its scripts must import the instance's own odoo package)
    venv_bin: Path
    update_modules: bool = True
    # odoo-bin for the update of chosen modules; None: look in the repositories
    odoo_bin: Path | None = None
    # the port Odoo listens on, passed to the odoo-bin OmniaCLI starts (restart
    # type process only); None: the port of the Odoo config
    http_port: int | None = None


UNIT_PORTS_SECONDS = 300
_unit_ports: dict[str, tuple[float, dict]] = {}


def unit_ports(instance: Instance) -> dict:
    """{http_port, gevent_port} that a systemd service's ExecStart passes to
    odoo-bin (--http-port, --gevent-port and their older names), asked of
    systemd at most every UNIT_PORTS_SECONDS; empty for anything else."""
    if instance.restart.type != "systemd":
        return {}
    service = instance.restart.service
    cached = _unit_ports.get(service)
    if cached and time.monotonic() - cached[0] < UNIT_PORTS_SECONDS:
        return cached[1]
    found: dict = {}
    try:
        done = subprocess.run(["systemctl", "show", "-p", "ExecStart", "--value", "--", service],
                              capture_output=True, text=True, timeout=10)
        match = discover._EXEC_ARGV.search(done.stdout if done.returncode == 0 else "")
    except (OSError, subprocess.SubprocessError):
        match = None
    if match:
        argv = match.group(1).split()
        at = next((i for i, arg in enumerate(argv) if Path(arg).name in discover.SCRIPTS), None)
        if at is not None:
            args = discover.parse_args(argv[at + 1:])
            found = {key: int(args[key]) for key in ("http_port", "gevent_port")
                     if str(args.get(key, "")).isdigit() and 1 <= int(args[key]) <= 65535}
    _unit_ports[service] = (time.monotonic(), found)
    return found


def _require(data: dict, key: str, where: str):
    if key not in data or data[key] in (None, ""):
        raise ConfigError(f"{where}: missing '{key}'")
    return data[key]


def _on(value) -> bool:
    """A posted checkbox or JSON flag: off when missing or false-like."""
    return value not in (None, False, "", "0", "false", "off")


# a backup without binary columns empties, when nobody chose, those of at
# least this many megabytes
BINARY_THRESHOLD_MB = 10
MB = 1 << 20


def backup_threshold(megabytes) -> int:
    """The threshold of the binary columns in bytes (BINARY_THRESHOLD_MB when
    it is not a number of at least 0)."""
    try:
        value = float(megabytes)
    except (TypeError, ValueError):
        value = -1
    return int((value if value >= 0 else BINARY_THRESHOLD_MB) * MB)


def column_value(column: dict) -> str:
    """How a column is named in the dialog and the options: table.column,
    schema.table.column outside public."""
    name = f"{column['table']}.{column['column']}"
    return name if column["schema"] == "public" else f"{column['schema']}.{name}"


def _size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def _column_rows(found: dict) -> list[dict]:
    """The binary columns that hold data, the biggest first, as rows of the
    backup dialog's list."""
    rows = []
    for c in sorted(found["columns"], key=lambda c: -c["bytes"]):
        if c["bytes"] <= 0:
            continue
        rows.append({"value": column_value(c), "label": column_value(c), "size": c["bytes"],
                     "detail": f"{_size(c['bytes'])} in {c['rows']} rows"
                               + (", NOT NULL: left ''" if c["not_null"] else "")})
    return rows


def _copy_what(params: dict) -> str:
    """What a copy of production loads, for the job title."""
    if params["backup"]:
        return params["backup"]
    binaries = ", binary columns emptied" if params.get("no_binaries") else ""
    if params.get("share_filestore"):
        return "new backup, filestore shared with production" + binaries
    return "new backup" + (" without filestore" if params["no_filestore"] else "") + binaries


def _filestores(production: Instance, test: Instance) -> tuple[Path, Path]:
    """The filestore folders of production and test, <data_dir>/filestore/<database>
    as Odoo makes them; refused when an Odoo config sets no data_dir (Odoo's
    default depends on the home of the user running it)."""
    found = []
    for inst in (production, test):
        data_dir = _data_dir(inst.options.odoo_config)
        if not data_dir:
            raise JobFailed(f"{inst.options.odoo_config} of {inst.key} sets no data_dir: "
                            "its filestore cannot be found to share it")
        found.append(Path(data_dir) / "filestore" / inst.options.database)
    return found[0], found[1]


def _data_dir(odoo_config: Path) -> str | None:
    """The data_dir option of an Odoo config, None when it is not set or not readable."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(odoo_config, encoding="utf-8") as fh:
            parser.read_file(fh)
    except (OSError, configparser.Error, UnicodeDecodeError):
        return None
    value = (parser.get("options", "data_dir", fallback="") or "").strip()
    return None if value in ("", "False", "None") else os.path.expanduser(value)


class OdooPlugin(ServicePlugin):
    name = "odoo"
    label = "Odoo"
    api_version = PLUGIN_API
    # a plain SQL dump too: load_sql.py, the filestore left as it is
    restores_sql = True

    def __init__(self):
        # what the core gives the routes; the copy of production uses it too
        # (router, called by the core when it serves the plugin)
        self._host: Host | None = None

    def parse_options(self, data: dict, where: str, restart_type: str) -> OdooOptions:
        http_port = data.get("http_port")
        if http_port in (None, "", 0):
            http_port = None
        else:
            if isinstance(http_port, bool) or not str(http_port).isdigit() or not 1 <= int(http_port) <= 65535:
                raise ConfigError(f"{where}.http_port: {http_port!r} is not a port (1-65535)")
            http_port = int(http_port)
            if restart_type != "process":
                # with a service, its unit or script starts odoo-bin, not OmniaCLI
                raise ConfigError(f"{where}.http_port: only with restart type process; "
                                  "for a service set it in the Odoo config")
        return OdooOptions(
            database=str(_require(data, "database", where)),
            odoo_config=Path(_require(data, "odoo_config", where)),
            venv_bin=Path(_require(data, "venv_bin", where)),
            update_modules=bool(data.get("update_modules", True)),
            odoo_bin=Path(data["odoo_bin"]) if data.get("odoo_bin") else None,
            http_port=http_port,
        )

    def options_to_dict(self, options: OdooOptions) -> dict:
        data = {
            "database": options.database,
            "odoo_config": str(options.odoo_config),
            "venv_bin": str(options.venv_bin),
            "update_modules": options.update_modules,
        }
        if options.odoo_bin is not None:
            data["odoo_bin"] = str(options.odoo_bin)
        if options.http_port is not None:
            data["http_port"] = options.http_port
        return data

    async def checks(self, instance: Instance) -> list[Check]:
        return await checks.instance_checks(instance)

    def server_checks(self, production: Instance, test: Instance) -> list[Check]:
        return checks.server_checks(production, test)

    async def after_pull(self, job: Job, instance: Instance) -> None:
        await ops.update_modules(job, instance)

    async def backup(self, job: Job, instance: Instance, dest_dir: Path, options: dict | None = None) -> Path:
        options = options or {}
        emptied = None
        if options.get("no_binaries"):
            emptied = await self._emptied(job, instance, options)
        return await ops.backup(job, instance, dest_dir, filestore=not options.get("no_filestore"),
                                emptied=emptied)

    async def _emptied(self, job: Job, instance: Instance, options: dict) -> list[dict]:
        """The binary columns a backup without them empties: those ticked
        (binary_columns), or, when nobody chose, every one holding at least
        the threshold."""
        odoo_bin = ops.find_odoo_bin(instance)
        major = ops.odoo_major(odoo_bin) if odoo_bin else None
        if major is not None and major >= 20:
            raise JobFailed("a backup without binary columns is not made for Odoo 20 and later "
                            "(OmniaCLI does not restore them)")
        found = (await ops.binary_columns(instance))["columns"]
        chosen = options.get("binary_columns")
        if chosen is None:
            limit = backup_threshold(options.get("binary_threshold_mb"))
            emptied = [c for c in found if c["bytes"] >= limit]
            job.log(f"--- binary columns of at least {limit // MB} MB emptied")
        else:
            wanted = set(chosen)
            emptied = [c for c in found if column_value(c) in wanted]
            gone = wanted - {column_value(c) for c in emptied}
            if gone:
                job.log(f"WARNING: no binary column {', '.join(sorted(gone))} in {instance.options.database}: "
                        "left out")
        for c in emptied:
            job.log(f"    {column_value(c)}: {c['bytes'] / MB:.1f} MB in {c['rows']} rows emptied")
        if not emptied:
            job.log("--- no binary column to empty: a whole backup")
        return emptied

    def backup_fields(self) -> list[Field]:
        return [Field("no_filestore", "Without filestore", kind="checkbox", default=False,
                      help="Database only, no attachments: a smaller backup. Restored, the instance has no "
                           "attachments (the restore drops its filestore)"),
                Field("no_binaries", "Without binary columns", kind="checkbox", default=False,
                      help="The binary fields kept in the database (previews, printouts of older "
                           "databases) are left empty: a smaller dump. Restored, those fields are empty"),
                Field("binary_threshold_mb", "Ticked from (MB)", kind="number",
                      default=BINARY_THRESHOLD_MB, shown_with="no_binaries"),
                Field("binary_columns", "Columns emptied", kind="checklist", shown_with="no_binaries",
                      threshold="binary_threshold_mb")]

    async def backup_choices(self, instance: Instance, key: str) -> dict:
        if key != "binary_columns":
            raise JobFailed(f"no choices for {key}")
        found = await ops.binary_columns(instance)
        return {"rows": _column_rows(found), "total": found.get("size"), "total_label": "Database on disk"}

    async def backup_estimate(self, instance: Instance) -> dict:
        found = await ops.binary_columns(instance)
        filestore = found.get("filestore") or {}
        return {"database": found.get("size") or 0, "files": filestore.get("bytes"),
                "files_off": "no_filestore", "list": "binary_columns", "list_on": "no_binaries",
                "lists": {"binary_columns": _column_rows(found)}}

    async def restore_room(self, instance: Instance) -> dict:
        found = await ops.restore_room(instance)
        notes = []
        host = found.get("db_host")
        if not found.get("data_directory"):
            notes.append(f"PostgreSQL runs on {host}: its disk is not checked from here"
                         if host not in ops.LOCAL_HOSTS and not str(host).startswith("/") else
                         "PostgreSQL does not tell its data folder to this user (not a superuser) and "
                         "pg_lsclusters does not find it: its disk is not checked")
        # where ops.restore unpacks: beside the zip, or run_as's staging
        temp = (str(ops.BACKUP_STAGING) if instance.run_as is not None
                else str(self._host.backup_folder(instance)) if self._host is not None else None)
        notes.append(f"the restore unpacks the backup in {temp} first" if temp
                     else "the folder where the restore unpacks the backup is not known: not checked")
        filestore = found.get("filestore") or {}
        return {"paths": {"database": found.get("data_directory"), "files": filestore.get("path"),
                          "temp": temp},
                "freed": {"database": found.get("database_bytes") or 0, "files": filestore.get("bytes") or 0},
                "notes": notes}

    def process_command(self, instance: Instance) -> tuple[list[str], Path]:
        return ops.process_command(instance)

    def process_config(self, instance: Instance) -> Path | None:
        return instance.options.odoo_config

    def web_port(self, instance: Instance) -> int | None:
        # a service started with --http-port (a hosting panel's units) listens
        # there, whatever its Odoo config says
        return (instance.options.http_port or unit_ports(instance).get("http_port")
                or odooconf.http_port(instance.options.odoo_config))

    def tunnel_address(self, instance: Instance, path: str) -> tuple[str, int] | None:
        port = self.web_port(instance)
        if not port:
            return None
        found = odooconf.tunnel_settings(instance.options.odoo_config)
        # Odoo listens on http_interface, all of them when it is unset
        host = found.get("interface") or "127.0.0.1"
        host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        # with workers, the bus (/websocket from Odoo 16, /longpolling
        # before) is served by the evented server on its own port
        if found.get("workers") and (path == "/websocket" or path.startswith(("/websocket/", "/longpolling"))):
            return host, unit_ports(instance).get("gevent_port") or found["evented_port"]
        return host, port

    def search_text(self, instance: Instance) -> list[str]:
        return [instance.options.database]

    def describe(self, instance: Instance) -> dict:
        return {"database": instance.options.database}

    def db_shell(self, instance: Instance) -> tuple[str, dict] | None:
        # the connection Odoo makes: its config's db_* options, in the
        # environment (a password is not on the command line)
        env = {"PGDATABASE": instance.options.database, "PGAPPNAME": "omniacli psql"}
        for key, value in odooconf.db_connection(instance.options.odoo_config).items():
            env[{"db_host": "PGHOST", "db_port": "PGPORT", "db_user": "PGUSER",
                 "db_password": "PGPASSWORD", "db_sslmode": "PGSSLMODE"}[key]] = value
        if instance.run_as is None:
            return "psql", env
        # with run_as, as the user Odoo runs as: PostgreSQL's peer login on
        # the local socket takes the system user; sudo keeps the PG*
        # variables (sudoers needs SETENV, the Run as check prints the line)
        return f"sudo -n -u {instance.run_as} --preserve-env={','.join(env)} {ops.psql_path()}", env

    def db_shell_as_service(self, instance: Instance) -> bool:
        return instance.run_as is None

    async def login_session(self, instance: Instance, request: str) -> dict:
        return await ops.login_session(instance, request)

    def own_user_code(self, instance: Instance) -> str | None:
        if instance.restart.type == "process":
            return ("Odoo itself runs as OmniaCLI's user, so a module's code reaches OmniaCLI's files, "
                    "whatever the shells: use a service with Run as")
        if instance.run_as is None:
            return ("without Run as the module updates run as OmniaCLI's user, so a module's code reaches "
                    "OmniaCLI's files, whatever the shells: set Run as")
        return None

    def script_runner(self, instance: Instance) -> tuple[Path, str | None, dict]:
        # the venv's python, which imports odoo as click-odoo does
        return instance.options.venv_bin / "python", instance.run_as, ops.odoo_env(instance)

    def script_env(self, instance: Instance) -> dict:
        return {"OMNIACLI_DATABASE": instance.options.database,
                "OMNIACLI_ODOO_CONFIG": str(instance.options.odoo_config)}

    async def discover(self, known: list[Instance]) -> list:
        return await discover.discover(known)

    def disk_paths(self, instance: Instance) -> list[tuple[str, str]]:
        data_dir = _data_dir(instance.options.odoo_config)
        return [("filestore", data_dir)] if data_dir else []

    async def archive_files(self, job: Job, instance: Instance) -> list[tuple[str, bytes]]:
        """Its Odoo config and the packages of its venv (pip freeze)."""
        found = []
        try:
            found.append(("odoo.conf", Path(instance.options.odoo_config).read_bytes()))
        except OSError as exc:
            job.log(f"WARNING: {instance.options.odoo_config} is not in the archive: {exc.strerror}")
        code, out = await capture([str(instance.options.venv_bin / "python"), "-m", "pip", "freeze",
                                   "--disable-pip-version-check"], timeout=120)
        if code == 0:
            found.append(("pip-freeze.txt", pip_lines(out)))
        else:
            job.log(f"WARNING: the Python packages of the venv are not listed: {out[-200:]}")
        return found

    async def summary(self, instance: Instance) -> dict:
        """The Odoo of its code (release.py), the workers of its config, the
        repository that holds odoo-bin (its commits are Odoo's updates)."""
        found: dict = {}
        odoo_bin = ops.find_odoo_bin(instance)
        if odoo_bin is not None:
            try:
                text = (ops.odoo_root(odoo_bin) / "odoo" / "release.py").read_text(encoding="utf-8")
                match = re.search(r"^version_info\s*=\s*\(\s*['\"]?(saas~)?(\d+)['\"]?\s*,\s*(\d+)", text, re.M)
                if match:
                    found["version"] = f"{'saas~' if match[1] else ''}{match[2]}.{match[3]}"
            except OSError:
                pass
            repo = next((r for r in instance.repositories if odoo_bin.parent == r.path), None)
            if repo is not None:
                found["odoo_repository"] = repo.name
        try:
            workers = ops.config_values(instance.options.odoo_config).get("workers")
            found["workers"] = int(workers) if workers is not None else 0
        except (OSError, ValueError, configparser.Error):
            pass
        return found

    def shell_paths(self, instance: Instance) -> list[dict]:
        """Its folders and files; odoo-bin with its venv's python, as the
        user it runs as."""
        opts = instance.options
        python = opts.venv_bin / "python"
        odoo_bin = ops.find_odoo_bin(instance)
        sudo = f"sudo -u {shlex.quote(instance.run_as)} " if instance.run_as else ""
        conf, db = shlex.quote(str(opts.odoo_config)), shlex.quote(opts.database)
        rows = [{"label": "Source", "value": str(odoo_bin.parent if odoo_bin else ""), "kind": "path"},
                {"label": "Config file", "value": str(opts.odoo_config), "kind": "path"},
                {"label": "Python interpreter", "value": str(python), "kind": "path"}]
        if instance.log_file is not None:
            rows.append({"label": "Log file", "value": str(instance.log_file), "kind": "path"})
        data_dir = _data_dir(opts.odoo_config)
        if data_dir:
            rows.append({"label": "Data folder", "value": data_dir, "kind": "path"})
        rows = [r for r in rows if r["value"]]
        if odoo_bin is not None:
            run = f"{sudo}{shlex.quote(str(python))} {shlex.quote(str(odoo_bin))}"
            rows += [{"label": "Odoo shell", "value": f"{run} shell -c {conf} -d {db} --no-http", "kind": "command"},
                     {"label": "Update all modules",
                      "value": f"{run} -c {conf} -d {db} -u all --stop-after-init --no-http", "kind": "command"}]
        rows.append({"label": "Install Python packages",
                     "value": f"{sudo}{shlex.quote(str(python))} -m pip install ...", "kind": "command"})
        return rows

    # --- the server form, the server page, the routes, MCP --------------

    mcp_help = MCP_HELP

    def templates_dir(self) -> Path:
        return Path(__file__).parent / "templates"

    def fields(self) -> list[Field]:
        return [
            Field("database", "Database", required=True),
            Field("odoo_config", "Odoo config file", "path", required=True, buttons=(
                FormButton("Reload", "form/config", only_with_value=False,
                           title="Read database, log file and repositories from this file"),)),
            Field("venv_bin", "Venv bin (click-odoo-contrib)", "path", required=True, buttons=(
                FormButton("pip requirements", "form/pip-requirements",
                           title="pip install, in this venv, the requirements.txt of Odoo and of the repositories below",
                           confirm="pip install the requirements.txt of Odoo and of the repositories in {venv_bin}?"),
                FormButton("pip click-odoo", "form/pip-cli",
                           title="pip install click-odoo-contrib, the scripts OmniaCLI runs, in this venv",
                           confirm="pip install click-odoo-contrib in {venv_bin}?"))),
            Field("http_port", "HTTP port", "number", restart_types=("process",),
                  placeholder="empty: the port of the Odoo config",
                  disabled_placeholder="only with restart type process",
                  help="Restart type process only: OmniaCLI starts odoo-bin with --http-port, "
                       "which wins over the Odoo config"),
            Field("odoo_bin", "odoo-bin (update of chosen modules)", "path",
                  placeholder="empty: odoo-bin found in a repository"),
            Field("update_modules", "Update changed modules", "checkbox", default=True),
        ]

    def actions(self) -> list[Action]:
        def as_whom(inst):
            return f" as {inst.run_as}" if inst.run_as else ""

        return [
            Action("update", "Update modules", self._update, group="git", icon="github",
                   dialog="update_dialog.html", prepare=_update_params, title=_update_title,
                   tooltip=UPDATE_TOOLTIP),
            Action("pip-requirements", "pip requirements", self._pip_requirements, group="python",
                   icon="python",
                   tooltip="pip install the requirements.txt of Odoo and of the repositories in the venv",
                   confirm=lambda inst: f"pip install, in {inst.options.venv_bin}{as_whom(inst)}, the "
                                        f"requirements.txt of Odoo and of every repository of {inst.key}?",
                   title=lambda inst, params: f"pip install requirements {inst.key}"),
            Action("pip-cli", "pip click-odoo", self._pip_cli, group="python", icon="python",
                   tooltip="pip install click-odoo-contrib, the scripts OmniaCLI runs in the venv",
                   confirm=lambda inst: f"pip install {ops.CLI_PACKAGE} in "
                                        f"{inst.options.venv_bin}{as_whom(inst)}?",
                   title=lambda inst, params: f"pip install {ops.CLI_PACKAGE} {inst.key}"),
            *_renew_actions(self._renew_expiration),
            Action("copy-production", "Copy production to test", self._copy_production, scope="server",
                   icon="backup", dialog="copy_dialog.html", prepare=self._copy_params,
                   available=lambda srv: srv.production is not None and srv.test is not None,
                   tooltip="Load a backup of production (a new one or one already made) into the "
                           "test database, neutralized, then update the modules and start test",
                   title=lambda srv, params: f"Copy production to test {srv.name} ({_copy_what(params)})"),
        ]

    def _copy_params(self, server: Server, params: dict) -> dict:
        """The backup to load: empty for a new one, else a zip of production's backups."""
        name = str(params.get("backup") or "").strip()
        if name:
            if self._host is None:
                raise ActionRefused("the routes of the Odoo plugin are not served")
            path = self._host.backup_folder(server.production) / name
            if not _BACKUP_NAME.fullmatch(name) or not path.is_file():
                raise ActionRefused(f"No backup {name} of {server.production.key}")
        # without filestore, or sharing production's: of a new backup only
        share = not name and _on(params.get("share_filestore"))
        no_filestore = not name and not share and _on(params.get("no_filestore"))
        no_binaries = not name and _on(params.get("no_binaries"))
        return {"backup": name, "no_filestore": no_filestore, "share_filestore": share,
                "no_binaries": no_binaries}

    async def _copy_production(self, job: Job, server: Server, params: dict) -> None:
        """Back up production (or take a backup of it), stop test, restore the
        backup into the test database, update the changed modules, start test."""
        prod, test = server.production, server.test
        if self._host is None:
            raise JobFailed("the routes of the Odoo plugin are not served: no backup folder")
        majors = {}
        for inst in (prod, test):
            odoo_bin = ops.find_odoo_bin(inst)
            majors[inst.role] = ops.odoo_major(odoo_bin) if odoo_bin else None
        if None not in majors.values() and majors["production"] != majors["test"]:
            raise JobFailed(f"production runs Odoo {majors['production']}, test Odoo {majors['test']}: "
                            "a database is not loaded into another version")
        if majors["test"] is not None and majors["test"] >= 20:
            raise JobFailed("click-odoo-restoredb does not restore Odoo 20 and later")
        shared = None
        if params.get("share_filestore"):
            shared = _filestores(prod, test)
            await ops.share_filestore(job, test, *shared, check=True)
        folder = self._host.backup_folder(prod)
        if params["backup"]:
            backup_zip = folder / params["backup"]
            if not backup_zip.is_file():
                raise JobFailed(f"No backup {params['backup']} of {prod.key}")
            job.log(f"--- backup of production: {backup_zip.name}")
        else:
            folder.mkdir(parents=True, exist_ok=True)
            # the columns emptied: the last backup dialog's choice of production
            backup_zip = await backup_into(job, prod, folder,
                                           {"no_filestore": params["no_filestore"] or shared is not None,
                                            "no_binaries": params.get("no_binaries", False)})
        await self._restore(job, test, backup_zip, True, shared)

    def restore_fields(self) -> list[Field]:
        return [Field("neutralize", "Neutralize (Odoo 16 and later): no scheduled actions, no outgoing mail",
                      kind="checkbox", default=True),
                # off by default: Log in as opens the copy as any user, the passwords kept
                Field("reset_passwords", "Every user's password set to admin (Log in as needs no password)",
                      kind="checkbox", default=False),
                Field("load_only", "Only load the database: not stopped (stopped during the load when "
                      "neutralized), no module update, no restart (development)", kind="checkbox", default=False)]

    async def restore(self, job: Job, instance: Instance, backup_zip: Path, options: dict) -> None:
        """Stop the instance, restore the backup into its database, update the
        changed modules, start it. Refused, before anything is touched, for a
        backup of another Odoo version and for Odoo 20 and later."""
        # a schedule saved before the option keeps its passwords
        await self._restore(job, instance, backup_zip, bool(options.get("neutralize", True)),
                            reset_passwords=bool(options.get("reset_passwords", False)),
                            load_only=bool(options.get("load_only", False)))

    def backup_problem(self, backup_zip: Path) -> str | None:
        if is_sql_dump(backup_zip.name):
            return sql_dump_problem(backup_zip)
        return ops.backup_problem(backup_zip)

    async def before_start(self, instance: Instance) -> None:
        """No database, or an empty one: odoo-bin would make a blank one of a
        name it does not find, and a service would fail on an empty one."""
        state, detail = await checks.database_state(instance)
        if state in checks.NO_DATABASE:
            raise JobFailed(f"{instance.key} is not started: {instance.options.database}: {detail}. "
                            "Restore a backup into it first")

    async def _restore(self, job: Job, instance: Instance, backup_zip: Path, neutralize: bool,
                       shared: tuple[Path, Path] | None = None, reset_passwords: bool = False,
                       load_only: bool = False) -> None:
        """restore(); with shared (production's filestore, the instance's), the
        instance's filestore is made of hard links to production's files after
        the restore of a backup without filestore; with reset_passwords every
        user's password becomes admin; with load_only the instance is neither
        stopped nor updated nor restarted."""
        odoo_bin = ops.find_odoo_bin(instance)
        major = ops.odoo_major(odoo_bin) if odoo_bin else None
        sql = is_sql_dump(backup_zip.name)
        found = None if sql else ops.backup_major(backup_zip)
        if sql:
            job.log(f"WARNING: {backup_zip.name} is a SQL dump: it names no Odoo version, not compared with "
                    "the instance's")
        elif found is None:
            job.log(f"WARNING: {backup_zip.name} names no Odoo version (no manifest.json): not compared "
                    "with the instance's")
        elif major is not None and found != major:
            raise JobFailed(f"{backup_zip.name} is a database of Odoo {found}, {instance.key} runs Odoo "
                            f"{major}: a database is not loaded into another version")
        major = major if major is not None else found
        if major is not None and major >= 20:
            raise JobFailed("a SQL dump is not loaded into Odoo 20 and later here (not verified)" if sql
                            else "click-odoo-restoredb does not restore Odoo 20 and later")
        if reset_passwords and major is None:
            raise JobFailed("the Odoo version is unknown (no odoo-bin, no manifest.json in the backup): "
                            "the passwords cannot be set to admin")
        if neutralize and major is not None and major < 16:
            neutralize = False
            job.log(f"WARNING: Odoo {major} cannot be neutralized (Odoo 16 and later): the copy keeps "
                    "the scheduled actions and outgoing mail servers of the backup")
        elif not neutralize:
            job.log("WARNING: not neutralized: the copy keeps the scheduled actions and outgoing mail "
                    "servers of the backup")
        # init.d: no stop from here; Odoo's drop of the database ends its
        # connections, and the restart at the end starts it on the copy
        stoppable = instance.restart.type in ("systemd", "process") and not load_only
        # only the database, neutralized: restored, then neutralized; a running Odoo would serve (and run the
        # crons of) the copy in between. A systemd unit (whose state is read) stopped for it, started again after
        paused = (load_only and neutralize and instance.restart.type == "systemd"
                  and await service_state(instance) in RUNNING_STATES)
        if paused:
            job.log(f"--- only the database is loaded: {instance.key} is not updated or restarted; its Odoo "
                    "stopped during the load when neutralized, started again after")
            await stop(job, instance)
        elif load_only:
            job.log(f"--- only the database is loaded: {instance.key} is not stopped, updated or restarted")
            if neutralize and instance.restart.type != "systemd":
                job.log(f"WARNING: {instance.key} is not a systemd unit: its state is not read, it is not stopped "
                        "during the load; until the copy is neutralized it may serve it")
        elif stoppable:
            await stop(job, instance)
        else:
            job.log(f"--- {instance.key} is an init.d service: not stopped, restarted at the end")
        try:
            if sql:
                errors = await ops.load_sql(job, instance, backup_zip, neutralize, instance.web_url)
                if errors:
                    job.log(f"WARNING: psql went past {errors} SQL error(s) of the dump (each one is above): "
                            "the database may differ from the dump where they are; the update of the "
                            "modules makes their report views again")
            else:
                await ops.restore(job, instance, backup_zip, neutralize)
            if shared:
                await ops.share_filestore(job, instance, *shared)
            if reset_passwords:
                await ops.reset_passwords(job, instance, major)
        except JobFailed:
            job.log(f"{instance.key}" + (" is left stopped" if stoppable or paused else " is not restarted")
                    + ": its database may be missing or half restored")
            raise
        if paused:
            try:
                await start(job, instance)
            except JobFailed as exc:
                raise JobFailed(f"{instance.key}: the database is restored and neutralized, but its Odoo did not "
                                f"start again: start it ({exc})") from None
        if load_only:
            job.log(f"WARNING: the modules of {instance.key} are not updated and it is not restarted (its Odoo "
                    "stopped during the load when neutralized): do it by hand when the code differs from the backup's")
            return
        await ops.update_modules(job, instance, force=True)
        if stoppable:
            await start(job, instance)
        else:
            await restart(job, instance)

    async def _update(self, job: Job, instance: Instance, params: dict) -> None:
        if self._host is not None:
            await backup_before_update(job, instance, self._host.backup_folder(instance))
        if params["mode"] == "chosen":
            await ops.update_chosen_modules(job, instance, params["modules"])
        else:
            await ops.update_modules(job, instance, force=True)
        if params["restart"]:
            await restart(job, instance)

    async def _renew_expiration(self, job: Job, instance: Instance, params: dict) -> None:
        await ops.renew_expiration(job, instance, params["days"])
        # a running Odoo keeps the old values in its cache
        if params["restart"]:
            await restart(job, instance)

    async def _pip_requirements(self, job: Job, instance: Instance, params: dict) -> None:
        await ops.install_requirements(job, instance.options.venv_bin, instance.options.odoo_bin,
                                       [r.path for r in instance.repositories], instance.run_as)

    async def _pip_cli(self, job: Job, instance: Instance, params: dict) -> None:
        await ops.install_cli(job, instance.options.venv_bin, instance.run_as)

    def router(self, host: Host):
        self._host = host
        router = APIRouter()

        def refuse(message: str):
            return JSONResponse({"error": message}, status_code=400)

        @router.get("/servers/{server}/{role}/addons")
        async def addons(server: str, role: str):
            """The modules the update dialog offers."""
            instance = host.instance(server, role)
            odoo_bin = ops.find_odoo_bin(instance)
            return {
                "addons": await asyncio.to_thread(ops.list_addons, instance),
                "odoo_bin": str(odoo_bin) if odoo_bin else None,
            }

        @router.get("/servers/{server}/{role}/addons/versions")
        async def addon_versions(server: str, role: str):
            """The installed and the available version of each module, asked
            after the list so that the dialog does not wait for the database."""
            instance = host.instance(server, role)
            try:
                return {"modules": await ops.module_versions(instance)}
            except JobFailed as exc:
                return JSONResponse({"error": str(exc)[-500:]}, status_code=502)

        @router.get("/servers/{server}/{role}/odoo-config", dependencies=[Depends(host.needs("developer"))])
        async def odoo_config(server: str, role: str):
            """The Odoo config tab: the options the instance's Odoo knows and
            the values of its config file."""
            instance = host.instance(server, role)
            found = await ops.odoo_options(instance)
            if "error" in found:
                return JSONResponse({"error": found["error"]}, status_code=502)
            return found

        @router.post("/servers/{server}/{role}/odoo-config", dependencies=[Depends(host.needs("admin"))])
        async def odoo_config_save(request: Request, server: str, role: str, payload: dict = Body(...)):
            """A job: the options changed written in the instance's Odoo config
            (write_config.py, as the user it runs as), then Odoo restarted."""
            instance = host.instance(server, role)
            values = payload.get("set") or {}
            unset = payload.get("unset") or []
            if not isinstance(values, dict) or not isinstance(unset, list) or not (values or unset):
                return refuse("Nothing changed")
            locked = ops.locked_options()
            touched = [str(k) for k in [*values, *unset]]
            if any(k in locked for k in touched):
                return refuse(f"{', '.join(k for k in touched if k in locked)}: set by the server's layout, not here")
            changes = {"set": {str(k): str(v) for k, v in values.items()}, "unset": [str(k) for k in unset]}
            again = payload.get("restart", True) is not False

            async def action(job):
                changed = await ops.write_odoo_options(job, instance, changes)
                job.log(f"changed: {', '.join(changed) or 'nothing'}")
                if again:
                    await restart(job, instance)

            job = host.submit(request, f"Odoo config of {instance.key}", [instance.key], action)
            return {"job": job.id}

        @router.post("/form/config", dependencies=[Depends(host.needs("admin"))])
        async def form_config(payload: dict = Body(...)):
            """The database, log file and repositories an Odoo config gives."""
            path = str((payload.get("values") or {}).get("odoo_config") or "").strip()
            if not path:
                return refuse("Set the Odoo config file first")
            try:
                found = await odooconf.read_odoo_config(path)
            except ConfigError as exc:
                return refuse(str(exc))
            return {"fill": {k: found[k] for k in ("database", "log_file") if found[k]},
                    "repositories": found["repositories"], "notes": found["notes"]}

        async def form_pip(request, payload: dict, kind: str):
            """The pip buttons of the server form: on the venv, odoo-bin and
            repository folders typed there, saved or not (a draft too)."""
            values = payload.get("values") or {}
            venv_bin = Path(str(values.get("venv_bin") or "").strip())
            if not venv_bin.is_absolute() or not os.access(venv_bin / "python", os.X_OK):
                return refuse(f"No python in {venv_bin}: set the venv's bin folder")
            odoo_text = str(values.get("odoo_bin") or "").strip()
            odoo_bin = Path(odoo_text) if odoo_text else None
            folders = [Path(str(r.get("path") or "").strip()) for r in values.get("repositories") or []
                       if isinstance(r, dict) and str(r.get("path") or "").strip()]
            folders = [p for p in folders if p.is_absolute() and p.is_dir()]
            run_as = str(values.get("run_as") or "").strip() or None
            if run_as is not None and not USER_NAME.fullmatch(run_as):
                return refuse(f"{run_as!r} is not a user name")
            name, role = str(payload.get("name") or "").strip(), str(payload.get("role") or "")
            # the instance's key when the form names one: its jobs wait for each other
            key = f"{name if SERVER_NAME.fullmatch(name) else 'form'}/{role if role in ROLES else 'venv'}"
            if kind == "requirements":
                job = host.submit(request, f"pip install requirements {key}", [key],
                                  lambda job: ops.install_requirements(job, venv_bin, odoo_bin, folders, run_as))
            else:
                job = host.submit(request, f"pip install {ops.CLI_PACKAGE} {key}", [key],
                                  lambda job: ops.install_cli(job, venv_bin, run_as))
            return {"job": job.id}

        @router.post("/form/pip-requirements", dependencies=[Depends(host.needs("admin"))])
        async def form_pip_requirements(request: Request, payload: dict = Body(...)):
            return await form_pip(request, payload, "requirements")

        @router.post("/form/pip-cli", dependencies=[Depends(host.needs("admin"))])
        async def form_pip_cli(request: Request, payload: dict = Body(...)):
            return await form_pip(request, payload, "cli")

        return router

    async def dev_setup(self, instance: Instance, repositories: list[dict]) -> dict:
        for repo, data in zip(instance.repositories, repositories):
            data["has_odoo_bin"] = (repo.path / "odoo-bin").is_file()
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(instance.options.odoo_config, encoding="utf-8")
        except (configparser.Error, UnicodeDecodeError):
            pass
        options = dict(parser.items("options")) if parser.has_section("options") else {}
        addons = []
        for raw in options.get("addons_path", "").replace("\n", ",").split(","):
            if not raw.strip():
                continue
            folder = Path(raw.strip()).resolve()
            owner = next((r for r in instance.repositories
                          if folder == r.path.resolve() or r.path.resolve() in folder.parents), None)
            addons.append({"repository": owner.name, "subpath": str(folder.relative_to(owner.path.resolve()))}
                          if owner else {"outside_repositories": str(folder)})
        odoo_bin = ops.find_odoo_bin(instance)
        _, python = await capture([instance.options.venv_bin / "python", "-c",
                                   "import sys; print('%d.%d.%d' % sys.version_info[:3])"])
        return {
            "database": instance.options.database,
            "odoo_version": ops.odoo_major(odoo_bin) if odoo_bin else None,
            "python": python or None,
            "addons_path": addons,
            "odoo_conf_options": {k: v for k, v in options.items() if not _PRIVATE.search(k)},
        }


def _renew_actions(run) -> list[Action]:
    """Renew expiration: the same button on test (a developer's) and on
    production, where it is an admin's and warns: a production's uuid is the
    one its Odoo subscription knows."""
    def action(suffix: str, role: str, production: bool, warning: str) -> Action:
        return Action(
            f"renew-expiration{suffix}", "Renew expiration", run, group="backup", icon="restart", role=role,
            params=_RENEW_PARAMS, prepare=_renew_params,
            available=lambda inst: (inst.role == "production") == production,
            tooltip="A new database.uuid and an expiration date of Odoo Enterprise days from now "
                    "(a development database whose subscription banner expired)",
            confirm=lambda inst: f"{warning}A new database.uuid and expiration date "
                                 f"for database {inst.options.database} of {inst.key}?",
            title=lambda inst, params: f"Renew expiration {inst.key} ({params['days']} days)")

    return [action("", "developer", False, ""),
            action("-production", "admin", True,
                   "This is a production database: a new uuid detaches it from its Odoo subscription. ")]


def _renew_params(instance: Instance, params: dict) -> dict:
    if not 1 <= params["days"] <= 3650:
        raise ActionRefused("Days until it expires: from 1 to 3650")
    return params


def _update_params(instance: Instance, params: dict) -> dict:
    """The update dialog's choice: the changed modules, or those chosen."""
    mode = params.get("mode")
    modules = [str(m).strip() for m in params.get("modules") or [] if str(m).strip()]
    if mode == "chosen":
        bad = [m for m in modules if not ops.ADDON_NAME.fullmatch(m)]
        if not modules or bad:
            raise ActionRefused(f"Invalid modules: {', '.join(bad)}" if bad else "Choose at least one module")
    elif mode != "changed":
        raise ActionRefused("mode must be 'changed' or 'chosen'")
    return {"mode": mode, "modules": modules if mode == "chosen" else [], "restart": bool(params.get("restart"))}


def _update_title(instance: Instance, params: dict) -> str:
    if params["mode"] == "chosen":
        title = f"Update {', '.join(params['modules'])} on {instance.key}"
    else:
        title = f"Update changed modules on {instance.key}"
    return title + (" + restart" if params["restart"] else "")
