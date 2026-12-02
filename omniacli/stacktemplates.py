# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The templates a workspace's instances are created from (docs/workspaces.md).

A template is a folder:

    template.json   what it is and what it asks: name, label, version, the
                    Odoo and database services, the addons path of its image,
                    where the customer's addons are mounted, the data folders
                    (and the user of the image that owns each), the fields
    compose.yaml    the project, with only ${...} variables: the fields' and
                    those OmniaCLI makes (GENERATED)
    odoo.conf.in    the Odoo configuration, with {{...}} placeholders

What a template's compose.yaml may hold is a closed list (check_compose):
root runs it, so a template, signed or not, may not open the machine. Every
value of a field is checked against the field (its choices or pattern), and
reaches .env only, never compose.yaml.

Published (templatestore.py), a template is an archive of its three files,
omniacli-template-<name>.tar.gz, made by pack (the release script runs
`omniacli template-pack`) and read back by unpack, which takes those three
regular files and nothing else.
"""

from __future__ import annotations

import ast
import gzip
import hashlib
import io
import json
import re
import secrets
import tarfile
from dataclasses import dataclass, field
from typing import Any
from pathlib import Path

import yaml

from . import machinedb
from .enterprise import MOUNT as ENTERPRISE_MOUNT

FILES =("template.json", "compose.yaml", "odoo.conf.in")
NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,62}")
FIELD_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
# the variables OmniaCLI gives every instance (in .env and odoo.conf)
GENERATED = ("PROJECT", "HTTP_PORT", "WEBSOCKET_PORT", "DB_PASSWORD", "DB_SUPER_PASSWORD", "SUBNET", "SLICE",
             "DB_USER", "DB_SOCKET", "DB_HOST", "DB_PORT", "BUILT_IMAGE")
# a template whose image is built on the machine (OpenERP 6.1, no official image; Carlo, 01/12/2026): its folder
# build/ holds the Dockerfile and the files it copies, the build context; the root helper builds it at the first
# creation (workspace-helper image) for the package's templates only, never one of the download server (an
# archive of the three files above). Its tag is of the context's own bytes (image_tag): a change makes another
# image, the same files the same one; the compose file names it ${BUILT_IMAGE}, which no other template may
BUILD_FOLDER = "build"
BUILD_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
BUILD_MAX_FILES = 16
IMAGE_PREFIX = "omniacli-local/"
BUILT_VARIABLE = "${BUILT_IMAGE}"
# what the panel does not do for a template's Odoo, each with the sentence that says why (template.json "off"): the
# features named, nothing else; and the path the monitor probes when /web/login is not one of that Odoo's
OFF_FEATURES = ("login_as", "setup", "options", "update", "modules", "monitor_requests", "profiler", "mail_capture")
PROBE_PATH = re.compile(r"/[A-Za-z0-9/_.-]{0,99}")
CONF_PLACEHOLDERS = ("ADDONS_PATH", "DB_NAME", "ADMIN_PASSWD", "DB_TEMPLATE")
# a template whose database is the machine's cluster (template.json
# "database": "machine", docs/adr/postgresql-della-macchina.md AD-001): no
# database service of its own; its Odoo service mounts the cluster's socket,
# exactly so, read only, and no other service does. The servers file says
# db_service MACHINE_DB_SERVICE of its instances (machinedb.DB_SERVICE)
# "database": "remote" (AD-003): no database service either; its Odoo service
# reaches a PostgreSQL of another machine (DB_HOST, DB_PORT) over TLS with
# the server's certificate verified against the CA given at the creation
# (config/db-ca.pem), never less
DATABASE_MODES = ("dedicated", "machine", "remote")
REMOTE_SSL = ("PGSSLMODE", "verify-full")
REMOTE_CA = ("PGSSLROOTCERT", "/etc/odoo/db-ca.pem")
REMOTE_CONF = "db_sslmode = verify-full"
SOCKET_MOUNT = f"${{DB_SOCKET}}:{machinedb.SOCKET_IN_ODOO}:ro"
MACHINE_DB_SERVICE = machinedb.DB_SERVICE
# the servers file's db_service of an instance on a database of another machine
REMOTE_DB_SERVICE = "remote"
# a value of a field: one line, no quote that .env would read
VALUE = re.compile(r"[^\n\r\"'`$\\]{0,200}")
# what a template's compose.yaml may hold, and nothing else
TOP_KEYS = {"name", "services", "networks"}
# the project's one network: a /24 of the workspaces' pool, which the
# firewall knows (workspacehelper.firewall); required, nothing else
NETWORKS = {"default": {"ipam": {"config": [{"subnet": "${SUBNET}"}]}}}
SERVICE_KEYS = {"image", "restart", "depends_on", "ports", "environment", "volumes", "healthcheck",
                "logging", "command", "user", "working_dir", "labels", "stop_grace_period", "cgroup_parent",
                "security_opt", "cap_drop", "cap_add", "pids_limit", "read_only", "tmpfs", "profiles", "networks",
                "pull_policy"}
# a service that runs only when its profile is on (COMPOSE_PROFILES in .env,
# written by the helper); its networks: the project's one, with other names
# in it at most (a DNS name of the project's network opens nothing)
PROFILE = re.compile(r"[a-z][a-z0-9-]{0,62}")
ALIAS = re.compile(r"[a-z][a-z0-9-]{0,62}")
# a staging's mail, caught in its own project (UX-008 §5.3): the service the
# templates run with this profile only, its SMTP port, its API on the
# loopback of its container (read by compose-helper mail-*, no port published)
MAIL_PROFILE = "mail-capture"
MAIL_SERVICE = "mail"
MAIL_SMTP_PORT = 1025
# its incoming mail (UX-008 §5.4): the service of the same profile that keeps
# one IMAP mailbox per address (GreenMail), read by Odoo's incoming servers
INBOX_SERVICE = "inbox"
INBOX_IMAP_PORT = 3143
# what odoo.conf says of the mail of a staging that catches it: the service,
# never a server of the parameters (they are not written)
MAIL_OPTIONS = {"smtp_server": MAIL_SERVICE, "smtp_port": str(MAIL_SMTP_PORT), "smtp_ssl": "False"}
MAIL_PARAMETERS = ("smtp_server", "smtp_port", "smtp_ssl", "smtp_user", "smtp_password")
# every service without new privileges and capabilities, with a limit of
# processes; what an image's entrypoint needs as root may be given back
SECURITY_OPT = ["no-new-privileges:true"]
CAP_DROP = ["ALL"]
CAP_ADD = {"CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE", "FOWNER"}
PIDS_LIMIT = (1, 4096)
# a tmpfs: always with its size, it is memory; the disk is for what is large
TMPFS = re.compile(r"/[A-Za-z0-9._/-]+:size=\d{1,4}m")
# every service in the workspace's systemd slice: its CPU and memory limits
CGROUP_PARENT = "${SLICE}"
# a port: on this machine only, its number from .env
PORT = re.compile(r"127\.0\.0\.1:\$\{[A-Z][A-Z0-9_]*\}:\d{1,5}")
# a mount: a folder of the instance (./ of its role, ../ of the instance)
MOUNT = re.compile(r"(\.\.?/[A-Za-z0-9._/-]+):(/[A-Za-z0-9._/-]+)(:ro)?")
VARIABLE = re.compile(r"\$\{([^}]*)\}")
PLACEHOLDER = re.compile(r"\{\{([A-Z_]+)\}\}")


class TemplateError(Exception):
    pass


@dataclass
class Field:
    name: str
    label: str
    default: str = ""
    choices: list[str] = field(default_factory=list)
    pattern: str = ""

    def check(self, value: str) -> str:
        value = str(value if value is not None else self.default).strip()
        if not VALUE.fullmatch(value):
            raise TemplateError(f"{self.label}: {value!r} has characters that are not allowed")
        if self.choices and value not in self.choices:
            raise TemplateError(f"{self.label}: {value!r} is not one of {', '.join(map(repr, self.choices))}")
        if self.pattern and not re.fullmatch(self.pattern, value):
            raise TemplateError(f"{self.label}: {value!r} is not valid")
        return value


# the Odoo options a workspace's admin may change (docs/workspaces.md,
# Editable Odoo parameters): never what OmniaCLI needs (addons_path,
# data_dir, the database, http, proxy_mode, logfile, admin_passwd)
EDITABLE = ("workers", "max_cron_threads", "limit_time_cpu", "limit_time_real", "limit_time_real_cron",
            "limit_time_worker_cron", "limit_memory_soft", "limit_memory_hard", "limit_request", "db_maxconn",
            "smtp_server", "smtp_port", "smtp_ssl", "smtp_user", "smtp_password", "email_from", "from_filter")
PARAMETER_TYPES = ("int", "mb", "bool", "text", "password")
# a text of odoo.conf: one line, printable, no ; or # that would start a comment
TEXT = re.compile(r"[^\x00-\x1f\x7f;#]{0,200}")
# the other options of Odoo (the Extended view of the page): a name of
# Odoo's options, a value of one line; never those of LOCKED_OPTIONS
OPTION_NAME = re.compile(r"[a-z_][a-z0-9_]{0,63}")
EXTRA_TEXT = re.compile(r"[^\x00-\x1f\x7f]{0,1000}")
EXTRA_MAX = 100
# the options of Odoo's command line only (actions, tests, translations):
# not of a config file, the Extended view does not list them
COMMAND_LINE_ONLY = frozenset({"config", "save", "init", "update", "reinit", "stop_after_init", "with_demo",
                               "without_demo", "skip_auto_install", "import_partial", "test_file", "test_enable",
                               "test_tags", "screencasts", "screenshots", "shell_interface", "translate_out",
                               "translate_in", "load_language", "overwrite_existing_translations", "language",
                               "dev_mode"})
# an option whose value is a secret: never sent back to the browser
SECRET_OPTION = re.compile(r"passw|secret|token|_key$|^key")
OPTIONS_MARK = "OMNIACLI-OPTIONS "


def options_answer(code: int, out: str) -> dict:
    """What config_options.py printed in the container: {options, version},
    or {error}."""
    for line in reversed(out.splitlines()):
        if line.startswith(OPTIONS_MARK):
            try:
                data = json.loads(line[len(OPTIONS_MARK):])
            except ValueError:
                break
            if isinstance(data, dict):
                return data
            break
    tail = " | ".join(out.splitlines()[-5:])
    return {"error": f"no answer (exit code {code}): {tail}"[:500]}


def _odoo_locked() -> set[str]:
    """The options the server's layout owns: write_config.py's LOCKED, read
    from its text (one list, standard library only, no import of the plugin)."""
    tree = ast.parse((Path(__file__).parent / "odoo" / "write_config.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "LOCKED" for t in node.targets):
            return set(ast.literal_eval(node.value))
    return set()


# the connection, the ports, the folders; the actions of a command line; and
# what a workspace's machine admins bound (the parameters, set only by those
# the template offers)
LOCKED_OPTIONS = frozenset({*_odoo_locked(), *EDITABLE, "admin_passwd", "without_demo", "test_enable",
                            "test_file", "test_tags", "dev_mode", "shell_interface", "translate_out",
                            "translate_in", "load_language", "overwrite_existing_translations",
                            "import_partial", "pg_path", "with_demo", "skip_auto_install", "screencasts",
                            "screenshots", "db_replica_host", "db_replica_port", "upgrade_path",
                            "pre_upgrade_scripts"})


@dataclass
class Parameter:
    """An Odoo option the workspace's admin may set: int (with bounds), mb
    (megabytes, written in bytes), bool, text, password (never shown back)."""
    name: str
    label: str
    type: str
    default: Any
    min: int | None = None
    max: int | None = None

    def check(self, value, bounds: tuple | None = None) -> Any:
        """The value, checked (bounds: the workspace's (min, max), else the template's)."""
        low, high = bounds if bounds else (self.min, self.max)
        if self.type in ("int", "mb"):
            try:
                number = int(str(value).strip())
            except ValueError:
                raise TemplateError(f"{self.label}: {value!r} is not a whole number") from None
            if (low is not None and number < low) or (high is not None and number > high):
                raise TemplateError(f"{self.label}: {number} is not between {low} and {high}")
            return number
        if self.type == "bool":
            if isinstance(value, bool):
                return value
            if str(value).lower() in ("true", "1", "on", "yes"):
                return True
            if str(value).lower() in ("false", "0", "off", "no", ""):
                return False
            raise TemplateError(f"{self.label}: {value!r} is not yes or no")
        text = str(value if value is not None else "").strip()
        if not TEXT.fullmatch(text):
            raise TemplateError(f"{self.label}: one line of at most 200 characters, without ; or #")
        return text

    def conf_value(self, value) -> str:
        if self.type == "mb":
            return str(int(value) * 1024 * 1024)
        if self.type == "bool":
            return "True" if value else "False"
        return str(value)

    def to_dict(self) -> dict:
        return {"name": self.name, "label": self.label, "type": self.type,
                "default": "" if self.type == "password" else self.default, "min": self.min, "max": self.max}


@dataclass
class Template:
    folder: Path
    name: str
    label: str
    version: str
    odoo_service: str
    db_service: str
    addons_path: list[str]
    customer_addons: str
    data: list[dict]
    fields: list[Field]
    compose: str
    conf: str
    parameters: list[Parameter] = field(default_factory=list)
    # dedicated (a db service of its own) or machine (the machine's cluster
    # of PostgreSQL postgres); a machine one names its dedicated twin
    database: str = "dedicated"
    postgres: str = ""
    dedicated: str = ""
    # the build context of its image (BUILD_FOLDER), None for a template of a published image
    build: Path | None = None
    off: dict = field(default_factory=dict)
    probe: str = ""

    @property
    def image_tag(self) -> str:
        """The local tag of the image built from build/: of its files' names and bytes, nothing of a user's."""
        if self.build is None:
            return ""
        digest = hashlib.sha256()
        for path in sorted(p for p in self.build.iterdir() if p.is_file()):
            digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
        return f"{IMAGE_PREFIX}{self.name}:{digest.hexdigest()[:16]}"

    @property
    def on_machine(self) -> bool:
        return self.database == "machine"

    @property
    def on_remote(self) -> bool:
        return self.database == "remote"

    @property
    def own_database(self) -> bool:
        """A database service of its own in the project (the dedicated one)."""
        return self.database == "dedicated"

    def parameter(self, name: str) -> Parameter | None:
        return next((p for p in self.parameters if p.name == name), None)

    def parameter_values(self, given: dict, bounds: dict | None = None) -> dict:
        """The editable parameters: given ones checked, the others their default."""
        unknown = set(given) - {p.name for p in self.parameters}
        if unknown:
            raise TemplateError(f"{self.name} has no editable parameter {', '.join(sorted(unknown))}")
        bounds = bounds or {}
        return {p.name: p.check(given[p.name], bounds.get(p.name)) if p.name in given else p.default
                for p in self.parameters}

    def conf_keys(self) -> set[str]:
        """The options its odoo.conf.in writes itself."""
        found = set()
        for line in self.conf.splitlines():
            key, sep, _ = line.partition("=")
            if sep and not key.lstrip().startswith((";", "#", "[")):
                found.add(key.strip())
        return found

    def locked_options(self) -> set[str]:
        """The options the Extended view does not set: the layout's, the
        template's own, its parameters."""
        return {*LOCKED_OPTIONS, *self.conf_keys(), *(p.name for p in self.parameters)}

    def extra_options(self, given) -> dict[str, str]:
        """The other Odoo options of a role (the Extended view), checked:
        {name: value}, an empty value left out."""
        if not isinstance(given, dict):
            raise TemplateError("the other options are a JSON object {name: value}")
        locked = self.locked_options()
        found = {}
        for key, value in given.items():
            key = str(key).strip()
            if not OPTION_NAME.fullmatch(key):
                raise TemplateError(f"{key!r} is not the name of an Odoo option")
            if key in locked:
                raise TemplateError(f"{key}: set by the template or the server's layout, not here")
            if isinstance(value, bool):
                value = "True" if value else "False"
            text = str(value if value is not None else "").strip()
            if not EXTRA_TEXT.fullmatch(text):
                raise TemplateError(f"{key}: one line of at most 1000 characters")
            if text:
                found[key] = text
        if len(found) > EXTRA_MAX:
            raise TemplateError(f"at most {EXTRA_MAX} other options")
        return dict(sorted(found.items()))

    def captures_mail(self) -> bool:
        """Its compose.yaml has the service that catches a staging's mail,
        under MAIL_PROFILE (a template of before has none)."""
        try:
            data = yaml.safe_load(self.compose)
        except yaml.YAMLError:
            return False
        svc = ((data or {}).get("services") or {}).get(MAIL_SERVICE) if isinstance(data, dict) else None
        return isinstance(svc, dict) and svc.get("profiles") == [MAIL_PROFILE]

    def receives_mail(self) -> bool:
        """It catches a staging's mail and has the service with the mailboxes
        Odoo reads, under the same profile (UX-008 §5.4); a template of
        before catches the outgoing mail only."""
        if not self.captures_mail():
            return False
        svc = (yaml.safe_load(self.compose).get("services") or {}).get(INBOX_SERVICE)
        return isinstance(svc, dict) and svc.get("profiles") == [MAIL_PROFILE]

    def values(self, given: dict) -> dict[str, str]:
        """The fields' values, checked; a field not given takes its default."""
        unknown = set(given) - {f.name for f in self.fields}
        if unknown:
            raise TemplateError(f"{self.name} has no field {', '.join(sorted(unknown))}")
        return {f.name: f.check(given.get(f.name)) for f in self.fields}

    def to_dict(self) -> dict:
        return {"name": self.name, "label": self.label, "version": self.version, "database": self.database,
                "dedicated": self.dedicated, "postgres": self.postgres,
                "fields": [{"name": f.name, "label": f.label, "default": f.default, "choices": f.choices,
                            "pattern": f.pattern} for f in self.fields],
                "parameters": [p.to_dict() for p in self.parameters],
                # what the panel does not do for its Odoo, with why; an image built on the machine
                "off": dict(self.off), "builds_image": self.build is not None}


def load_template(folder: Path, may_build: bool = True) -> Template:
    """The template in folder, checked; may_build: it may build its image
    (the package's folder; never one of the download server)."""
    folder = Path(folder)
    for name in FILES:
        path = folder / name
        if path.is_symlink() or not path.is_file():
            raise TemplateError(f"{folder} holds no {name}")
    try:
        meta = json.loads((folder / "template.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TemplateError(f"{folder}/template.json: {exc}") from None
    if not isinstance(meta, dict):
        raise TemplateError(f"{folder}/template.json is not an object")
    name = str(meta.get("name") or "")
    if not NAME.fullmatch(name) or name != folder.name:
        raise TemplateError(f"{folder}: the template's name {name!r} must be its folder's, a-z 0-9 . -")
    fields = []
    for item in meta.get("fields") or []:
        item = item if isinstance(item, dict) else {}
        key = str(item.get("name") or "")
        if not FIELD_NAME.fullmatch(key) or key in GENERATED:
            raise TemplateError(f"{name}: {key!r} is not a field name (A-Z 0-9 _, not {', '.join(GENERATED)})")
        pattern = str(item.get("pattern") or "")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise TemplateError(f"{name}: the pattern of {key}: {exc}") from None
        fields.append(Field(key, str(item.get("label") or key), str(item.get("default") or ""),
                            [str(c) for c in item.get("choices") or []], pattern))
    data = []
    for item in meta.get("data") or []:
        item = item if isinstance(item, dict) else {}
        path = str(item.get("path") or "")
        owner = str(item.get("owner") or "")
        if not re.fullmatch(r"[a-z0-9_-]+(/[a-z0-9_-]+)*", path):
            raise TemplateError(f"{name}: data path {path!r} is not a folder of the instance")
        if owner and not re.fullmatch(r"\d{1,9}:\d{1,9}", owner):
            raise TemplateError(f"{name}: data owner {owner!r} is not uid:gid")
        data.append({"path": path, "owner": owner})
    parameters = []
    conf_keys = {line.partition("=")[0].strip() for line in (folder / "odoo.conf.in").read_text(encoding="utf-8").splitlines()}
    for item in meta.get("parameters") or []:
        item = item if isinstance(item, dict) else {}
        key, kind = str(item.get("name") or ""), str(item.get("type") or "")
        if key not in EDITABLE or key in conf_keys or key in (p.name for p in parameters):
            raise TemplateError(f"{name}: parameter {key!r} is not one of {', '.join(EDITABLE)} "
                                "(once, and not in odoo.conf.in)")
        if kind not in PARAMETER_TYPES:
            raise TemplateError(f"{name}: parameter {key}: type {kind!r} is not one of {', '.join(PARAMETER_TYPES)}")
        low, high = item.get("min"), item.get("max")
        param = Parameter(key, str(item.get("label") or key), kind, None,
                          int(low) if low is not None else None, int(high) if high is not None else None)
        try:
            param.default = param.check(item.get("default", ""))
        except TemplateError as exc:
            raise TemplateError(f"{name}: the default of {exc}") from None
        parameters.append(param)
    mode = str(meta.get("database") or "dedicated")
    if mode not in DATABASE_MODES:
        raise TemplateError(f"{name}: database {mode!r} is not one of {', '.join(DATABASE_MODES)}")
    postgres, dedicated = str(meta.get("postgres") or ""), str(meta.get("dedicated") or "")
    if mode == "machine" and (postgres not in machinedb.MAJORS or not NAME.fullmatch(dedicated)):
        raise TemplateError(f"{name}: a template on the machine's cluster names its PostgreSQL "
                            f"({', '.join(machinedb.MAJORS)}) and its dedicated twin")
    # a dedicated one may name the major of its database service (its image postgres:<major>): the
    # New instance dialog says why a version whose PostgreSQL is not the cluster's is not offered there
    if mode == "dedicated" and postgres and not re.fullmatch(r"\d{1,3}", postgres):
        raise TemplateError(f"{name}: postgres {postgres!r} is the major of its PostgreSQL, as 17")
    build = folder / BUILD_FOLDER
    if build.is_symlink() or (build.exists() and not build.is_dir()):
        raise TemplateError(f"{name}: {BUILD_FOLDER} is not a folder")
    if build.is_dir():
        if not may_build:
            raise TemplateError(f"{name}: a template that builds its image is the package's only")
        files = list(build.iterdir())
        if (not (build / "Dockerfile").is_file() or len(files) > BUILD_MAX_FILES
                or any(p.is_symlink() or not p.is_file() or not BUILD_FILE.fullmatch(p.name)
                       or p.stat().st_size > MAX_FILE for p in files)):
            raise TemplateError(f"{name}: {BUILD_FOLDER}/ holds a Dockerfile and at most {BUILD_MAX_FILES} regular "
                                f"files of at most {MAX_FILE} bytes, named a-z A-Z 0-9 . _ -")
    off = meta.get("off") or {}
    if not isinstance(off, dict) or not set(off) <= set(OFF_FEATURES) or not all(
            isinstance(v, str) and v.strip() for v in off.values()):
        raise TemplateError(f"{name}: off is {{feature: why}}, the features among {', '.join(OFF_FEATURES)}")
    probe = str(meta.get("probe") or "")
    if probe and not PROBE_PATH.fullmatch(probe):
        raise TemplateError(f"{name}: probe is a path of the web server, as /web/login")
    template = Template(
        folder=folder, name=name, label=str(meta.get("label") or name), version=str(meta.get("version") or ""),
        odoo_service=str(meta.get("odoo_service") or "odoo"),
        db_service={"machine": MACHINE_DB_SERVICE, "remote": REMOTE_DB_SERVICE}.get(
            mode, str(meta.get("db_service") or "db")),
        database=mode, postgres=postgres if mode != "remote" else "", dedicated=dedicated if mode == "machine" else "",
        addons_path=[str(p) for p in meta.get("addons_path") or []],
        customer_addons=str(meta.get("customer_addons") or ""), data=data, fields=fields,
        compose=(folder / "compose.yaml").read_text(encoding="utf-8"),
        conf=(folder / "odoo.conf.in").read_text(encoding="utf-8"), parameters=parameters,
        build=build if build.is_dir() else None, off={k: str(v) for k, v in off.items()}, probe=probe)
    found = check_compose(template)
    if found:
        raise TemplateError(f"{name}: its compose.yaml is refused:\n  " + "\n  ".join(found))
    return template


def check_compose(template: Template) -> list[str]:
    """Why the template's compose.yaml may not be run as root; [] when it may."""
    found = []
    known = {*GENERATED, *(f.name for f in template.fields)}
    for name in VARIABLE.findall(template.compose):
        if name not in known:
            found.append(f"${{{name}}} is neither a field nor one OmniaCLI makes")
    if template.build is None and BUILT_VARIABLE in template.compose:
        found.append(f"{BUILT_VARIABLE}: the image built on the machine, for a template with {BUILD_FOLDER}/ only")
    try:
        data = yaml.safe_load(template.compose)
    except yaml.YAMLError as exc:
        return [f"not YAML: {exc}"]
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
        return ["no services"]
    found += [f"{key}: not allowed (only {', '.join(sorted(TOP_KEYS))})" for key in data if key not in TOP_KEYS]
    if data.get("networks") != NETWORKS:
        found.append("networks: must be exactly default with ipam.config [subnet: ${SUBNET}]")
    for svc_name, svc in data["services"].items():
        where = f"services.{svc_name}"
        if not isinstance(svc, dict):
            found.append(f"{where}: not a mapping")
            continue
        found += [f"{where}.{key}: not allowed" for key in svc if key not in SERVICE_KEYS]
        if "pull_policy" in svc and svc["pull_policy"] != "never":
            found.append(f"{where}.pull_policy: never only (an image built on the machine)")
        elif svc.get("image") == BUILT_VARIABLE and svc.get("pull_policy") != "never":
            found.append(f"{where}: an image built on the machine says pull_policy: never (no registry asked for it)")
        if svc.get("cgroup_parent") != CGROUP_PARENT:
            found.append(f"{where}.cgroup_parent: must be {CGROUP_PARENT} (the workspace's CPU and memory)")
        if svc.get("security_opt") != SECURITY_OPT:
            found.append(f"{where}.security_opt: must be {SECURITY_OPT}")
        if svc.get("cap_drop") != CAP_DROP:
            found.append(f"{where}.cap_drop: must be {CAP_DROP}")
        if svc.get("read_only") is not True:
            found.append(f"{where}.read_only: must be true (what is written goes on the workspace's disk)")
        tmpfs = svc.get("tmpfs") or []
        if not isinstance(tmpfs, list) or not all(isinstance(t, str) and TMPFS.fullmatch(t) for t in tmpfs):
            found.append(f"{where}.tmpfs: only <path>:size=<n>m")
        added = svc.get("cap_add") or []
        if not isinstance(added, list) or not set(map(str, added)) <= CAP_ADD:
            found.append(f"{where}.cap_add: only {', '.join(sorted(CAP_ADD))}")
        profiles = svc.get("profiles", [])
        if not isinstance(profiles, list) or not all(isinstance(p, str) and PROFILE.fullmatch(p) for p in profiles):
            found.append(f"{where}.profiles: a list of names (a-z 0-9 -)")
        if "networks" in svc:
            nets = svc["networks"]
            aliases = (nets.get("default") or {}).get("aliases") if isinstance(nets, dict) else None
            if not (isinstance(nets, dict) and set(nets) == {"default"} and isinstance(nets["default"], dict)
                    and set(nets["default"]) == {"aliases"} and isinstance(aliases, list)
                    and all(isinstance(a, str) and ALIAS.fullmatch(a) and a not in data["services"] for a in aliases)):
                found.append(f"{where}.networks: only default with aliases, names (a-z 0-9 -) of no other service")
        limit = svc.get("pids_limit")
        if type(limit) is not int or not PIDS_LIMIT[0] <= limit <= PIDS_LIMIT[1]:
            found.append(f"{where}.pids_limit: a number, {PIDS_LIMIT[0]} to {PIDS_LIMIT[1]}, is required")
        for port in svc.get("ports") or []:
            if not (isinstance(port, str) and PORT.fullmatch(port)):
                found.append(f"{where}.ports: {port!r} is not 127.0.0.1:${{VARIABLE}}:<port>")
        for mount in svc.get("volumes") or []:
            if mount == SOCKET_MOUNT and template.on_machine and svc_name == template.odoo_service:
                continue
            match = MOUNT.fullmatch(mount) if isinstance(mount, str) else None
            if match is None:
                found.append(f"{where}.volumes: {mount!r} is not ./<folder>:<path>[:ro] or ../<folder>:<path>[:ro]")
                continue
            source = match.group(1)
            parts = source.split("/")
            if ".." in parts[1:] or (parts[0] == ".." and len(parts) < 2):
                found.append(f"{where}.volumes: {source} leaves the instance's folder")
            if (source.startswith("../") or source.rstrip("/") in ("./config", "./addons")) and not match.group(3):
                found.append(f"{where}.volumes: {source} must be mounted read only (:ro)")
        logging = svc.get("logging") or {}
        options = logging.get("options") or {} if isinstance(logging, dict) else {}
        if not (isinstance(logging, dict) and logging.get("driver") == "json-file"
                and options.get("max-size") and options.get("max-file")):
            found.append(f"{where}.logging: json-file with max-size and max-file is required")
    if "DB_SUPER_PASSWORD" in str((data["services"].get(template.odoo_service) or {}).get("environment")):
        found.append(f"services.{template.odoo_service}: the database's superuser password is not for Odoo")
    if template.build is not None and (data["services"].get(template.odoo_service) or {}).get("image") != BUILT_VARIABLE:
        found.append(f"services.{template.odoo_service}.image: {BUILT_VARIABLE}, its own image built from "
                     f"{BUILD_FOLDER}/")
    if template.on_machine:
        if template.odoo_service not in data["services"]:
            found.append(f"service {template.odoo_service} is required")
        elif SOCKET_MOUNT not in ((data["services"][template.odoo_service] or {}).get("volumes") or []):
            found.append(f"services.{template.odoo_service}: the machine's cluster is reached by {SOCKET_MOUNT}")
        if template.db_service in data["services"]:
            found.append(f"services.{template.db_service}: a template on the machine's cluster has no such service")
        if "{{DB_TEMPLATE}}" not in template.conf:
            found.append("odoo.conf.in: db_template = {{DB_TEMPLATE}} is required on the machine's cluster")
    elif template.on_remote:
        odoo = data["services"].get(template.odoo_service)
        if not isinstance(odoo, dict):
            found.append(f"service {template.odoo_service} is required")
        else:
            env = odoo.get("environment") if isinstance(odoo.get("environment"), dict) else {}
            for key, value in (REMOTE_SSL, REMOTE_CA):
                if str(env.get(key)) != value:
                    found.append(f"services.{template.odoo_service}.environment: {key}: {value} is required "
                                 "(a database of another machine is reached over verified TLS only)")
        if template.db_service in data["services"]:
            found.append(f"services.{template.db_service}: a template on a database of another machine has no such service")
        if REMOTE_CONF not in template.conf:
            found.append(f"odoo.conf.in: {REMOTE_CONF} is required for a database of another machine")
    elif template.odoo_service not in data["services"] or template.db_service not in data["services"]:
        found.append(f"services {template.odoo_service} and {template.db_service} are required")
    elif template.postgres and (data["services"][template.db_service] or {}).get("image") not in postgres_images(
            template.postgres):
        found.append(f"services.{template.db_service}.image: {' or '.join(postgres_images(template.postgres))}, "
                     "the PostgreSQL its "
                     "template.json names")
    for name in (template.odoo_service, *((template.db_service,) if template.own_database else ())):
        if isinstance(data["services"].get(name), dict) and data["services"][name].get("profiles"):
            found.append(f"services.{name}: runs always, without profiles")
    for name in PLACEHOLDER.findall(template.conf):
        if name not in CONF_PLACEHOLDERS:
            found.append(f"odoo.conf.in: {{{{{name}}}}} is not one of {', '.join(CONF_PLACEHOLDERS)}")
    return found


def postgres_images(major: str) -> tuple[str, ...]:
    """The images of PostgreSQL major a template's database service may run:
    the one with pgvector (machinedb.IMAGE, the templates' own) and the
    official one (a template of before, a downloaded one)."""
    return tuple(dict.fromkeys(i for i in (machinedb.IMAGE.get(major), f"postgres:{major}") if i))


def env_text(values: dict[str, str]) -> str:
    """.env: KEY=value per line, the values already checked."""
    for key, value in values.items():
        if not FIELD_NAME.fullmatch(key) or not VALUE.fullmatch(value):
            raise TemplateError(f"{key}: not a value for .env")
    return "".join(f"{key}={value}\n" for key, value in values.items())


def conf_text(template: Template, database: str, admin_password: str, customer_repos: list[str],
              parameters: dict | None = None, debug: bool = False, extra: dict | None = None,
              mail_capture: bool = False, db_template: str = "", replica: tuple[str, int] | None = None,
              replica_verified: bool = False, odoo_enterprise: bool = False) -> str:
    """The Odoo configuration: Odoo Enterprise first when it is on (UX-012:
    root's copy, mounted on enterprise.MOUNT), the image's addons, then the customer's
    repositories; then the editable parameters (checked: parameter_values),
    the other options (checked: extra_options) and, with debug,
    log_level = debug (over a log_level of the others). With mail_capture
    (a staging's) the SMTP server is the project's mail service, whatever
    the parameters say."""
    if mail_capture:
        # written once, below: Odoo refuses a config with an option twice
        parameters = {k: v for k, v in (parameters or {}).items() if k not in MAIL_PARAMETERS}
        extra = {k: v for k, v in (extra or {}).items() if k not in MAIL_PARAMETERS}
    addons = [*([ENTERPRISE_MOUNT] if odoo_enterprise else []), *template.addons_path,
              *(f"{template.customer_addons}/{repo}" for repo in customer_repos if template.customer_addons)]
    values = {"ADDONS_PATH": ",".join(addons), "DB_NAME": database, "ADMIN_PASSWD": admin_password,
              "DB_TEMPLATE": db_template or "template0"}
    text = PLACEHOLDER.sub(lambda m: values[m.group(1)], template.conf)
    if db_template and "{{DB_TEMPLATE}}" not in template.conf:
        # a database of its own with pgvector (machinedb.VECTOR_TEMPLATE): what Odoo creates comes from the
        # template with vector, which its role may not make
        text = text.rstrip("\n") + "\n; what Odoo creates (a restore, a staging) comes from this template, with vector\n" \
            f"db_template = {db_template}\n"
    lines = []
    for name, value in (parameters or {}).items():
        param = template.parameter(name)
        if template.on_machine and name == "db_maxconn":
            # the cluster lets its role open so many, whatever a bound says
            value = min(int(value), machinedb.ROLE_LIMIT)
        if param is not None and not (param.type in ("text", "password") and value == ""):
            lines.append(f"{name} = {param.conf_value(value)}")
    for name, value in (extra or {}).items():
        if not (debug and name == "log_level"):
            lines.append(f"{name} = {value}")
    if debug:
        lines.append("log_level = debug")
    if lines:
        text = text.rstrip("\n") + "\n; the parameters set on the workspace's page\n" + "\n".join(lines) + "\n"
    if mail_capture:
        text = text.rstrip("\n") + "\n; a staging: its mail goes to the service of its project that catches it\n" + \
            "".join(f"{k} = {v}\n" for k, v in MAIL_OPTIONS.items())
    if replica:
        # AD-004: Odoo (18 and later) sends its read-only requests to the replica, the writes to the
        # database; it never moves to the replica by itself when the database is gone
        said = ("the read replica of the machine's cluster, on another machine" if replica_verified
                else "the read replica of its database, given at the creation")
        text = text.rstrip("\n") + f"\n; {said}\n" + \
            f"db_replica_host = {replica[0]}\ndb_replica_port = {int(replica[1])}\n"
        if replica_verified and not re.search(r"(?m)^db_sslmode\s*=", text):
            # Odoo reaches the replica with the user, the password and the sslmode of the database
            # (sql_db.connection_info_for): verify-full, with the replica's CA in PGSSLROOTCERT. The
            # database itself is the cluster's Unix socket, where libpq does not use TLS at all
            text += "db_sslmode = verify-full\n"
    return text


def new_password() -> str:
    """A password of .env and odoo.conf; never one that starts with -: the official images' entrypoint gives
    it to wait-for-psql.py as --db_password <password>, which reads it as an option (lab5, 01/12/2026)."""
    while True:
        found = secrets.token_urlsafe(24)
        if not found.startswith("-"):
            return found


def version_key(version: str) -> tuple:
    """2026.1.10 after 2026.1.9; a version not of numbers comes first."""
    parts = str(version).split(".")
    return tuple(int(p) for p in parts) if all(p.isdigit() for p in parts) else ()


def available(folders: list[Path], package: bool = True) -> dict[str, Template]:
    """The templates of folders: of two with one name (the package's and a
    downloaded one) the higher version, the first folder's when equal; a
    folder that is not a valid template is left out. Only the first folder,
    when it is the package's (package), may hold a template that builds its
    image: as the root helper (workspacehelper.template_named)."""
    found: dict[str, Template] = {}
    for index, base in enumerate(folders):
        if not base.is_dir():
            continue
        for folder in sorted(base.iterdir()):
            if not folder.is_dir() or folder.is_symlink():
                continue
            try:
                template = load_template(folder, may_build=package and index == 0)
            except TemplateError:
                continue
            if folder.name not in found or version_key(template.version) > version_key(found[folder.name].version):
                found[folder.name] = template
    return found


# --- published: an archive of the three files ------------------------------

ARCHIVE_PREFIX = "omniacli-template-"
ARCHIVE_SUFFIX = ".tar.gz"
MAX_FILE = 256 * 1024


def archive_name(name: str) -> str:
    return f"{ARCHIVE_PREFIX}{name}{ARCHIVE_SUFFIX}"


def pack(folder: Path, dest_dir: Path) -> dict:
    """The archive of the template in folder, into dest_dir, once it checks;
    the same bytes for the same files (no time, no owner). Its entry of the
    index: name, label, description, version, file."""
    template = load_template(folder)
    if template.build is not None:
        raise TemplateError(f"{template.name}: a template that builds its image is the package's only: "
                            "it is not published")
    meta = json.loads((Path(folder) / "template.json").read_text(encoding="utf-8"))
    path = Path(dest_dir) / archive_name(template.name)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name in sorted(FILES):
            data = (Path(folder) / name).read_bytes()
            if len(data) > MAX_FILE:
                raise TemplateError(f"{folder}/{name}: more than {MAX_FILE} bytes")
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            tar.addfile(info, io.BytesIO(data))
    with open(path, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as out:
        out.write(buffer.getvalue())
    return {"name": template.name, "label": template.label, "description": str(meta.get("description") or ""),
            "version": template.version, "file": path.name}


def unpack(archive: Path, dest: Path) -> None:
    """The three files of a template's archive into the folder dest (made
    here); anything else in the archive refuses it."""
    try:
        with tarfile.open(archive, "r:gz") as tar:
            members = tar.getmembers()
            if sorted(m.name for m in members) != sorted(FILES):
                raise TemplateError(f"{archive.name} holds {', '.join(sorted(m.name for m in members))}, "
                                    f"not {', '.join(sorted(FILES))}")
            dest.mkdir(mode=0o755)
            for member in members:
                if not member.isreg() or member.size > MAX_FILE:
                    raise TemplateError(f"{archive.name}: {member.name} is not a file of at most {MAX_FILE} bytes")
                data = tar.extractfile(member).read(MAX_FILE + 1)
                (dest / member.name).write_bytes(data)
                (dest / member.name).chmod(0o644)
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise TemplateError(f"{archive.name}: not a template's archive: {exc}") from None
