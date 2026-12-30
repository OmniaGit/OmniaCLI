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

import base64
import gzip
import io
import json
import re
import secrets
import tarfile
from dataclasses import dataclass, field
from typing import Any
from pathlib import Path

import yaml

FILES = ("template.json", "compose.yaml", "odoo.conf.in")
NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,62}")
FIELD_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
# the variables OmniaCLI gives every instance (in .env and odoo.conf)
GENERATED = ("PROJECT", "HTTP_PORT", "WEBSOCKET_PORT", "DB_PASSWORD", "DB_SUPER_PASSWORD", "SUBNET", "SLICE")
# and those of a template with CAD services: the password of their desktops
# (user CAD_USER), and the Authorization header of a Basic login with it
CAD_GENERATED = ("CAD_PASSWORD", "CAD_AUTH")
CAD_USER = "odoo"
# and the network of its CADs (CAD_NETWORK)
CAD_SUBNET = "CAD_SUBNET"
# a repository a template has cloned into its instances when they are made:
# https only, no user or token in it (they are the workspace's git credentials)
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
REPOSITORY_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::\d{1,5})?/[A-Za-z0-9._~/-]+")
BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
CONF_PLACEHOLDERS = ("ADDONS_PATH", "DB_NAME", "ADMIN_PASSWD")
# a value of a field: one line, no quote that .env would read
VALUE = re.compile(r"[^\n\r\"'`$\\]{0,200}")
# what a template's compose.yaml may hold, and nothing else
TOP_KEYS = {"name", "services", "networks"}
# the project's network: a /24 of the workspaces' pool, which the firewall
# knows (workspacehelper.firewall); required, nothing else
NETWORKS = {"default": {"ipam": {"config": [{"subnet": "${SUBNET}"}]}}}
# and, with CAD services, theirs: a desktop runs what its user types, so it
# is on this network only, which docker gives no way out (internal: no route,
# no names of the internet). A /24 of the pool too: the firewall drops what
# they send to the machine's address on it. Never the database's
CAD_NETWORK = "cad"
CAD_NETWORKS = {**NETWORKS, CAD_NETWORK: {"internal": True, "ipam": {"config": [{"subnet": "${CAD_SUBNET}"}]}}}
SERVICE_KEYS = {"image", "restart", "depends_on", "ports", "environment", "volumes", "healthcheck",
                "logging", "command", "user", "working_dir", "labels", "stop_grace_period", "cgroup_parent",
                "security_opt", "cap_drop", "cap_add", "pids_limit", "read_only", "tmpfs", "networks"}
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
# a CAD service (labels omniacli.kind: cad): a desktop in the browser, as
# FreeCAD's image; it may write its own files, have more shared memory and
# the GPU's render node, and only where the machine's admin allows it
# (workspaces.cad_services); every other rule holds for it too
CAD_LABEL = ("omniacli.kind", "cad")
CAD_KEYS = {"shm_size", "devices", "cpus", "mem_limit", "memswap_limit"}
CAD_DEVICES = {"/dev/dri/renderD128:/dev/dri/renderD128"}
CAD_SHM = re.compile(r"(\d{1,4})([mg])")
CAD_SHM_MAX_MB = 2048
# what one CAD container may use at most, required: a heavy model stops
# there, it does not take what Odoo and the workspace's other instances need
# (the slice holds the workspace as a whole only). A number, or a field of
# the template whose choices are all such numbers; memswap_limit as
# mem_limit: no swap
CAD_CPUS = re.compile(r"\d{1,3}(\.\d{1,2})?")
CAD_CPUS_RANGE = (0.5, 64)
CAD_MEMORY = re.compile(r"(\d{1,6})([mg])")
CAD_MEMORY_RANGE_MB = (512, 262144)
# and which CAD it is (label omniacli.cad: freecad, solidcraft, ...), what
# the machine channel tells the instance's Odoo
CAD_TYPE_LABEL = "omniacli.cad"
CAD_TYPE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
# the machine channel (omniacli/machinechannel.py): the folder of the role
# that holds OmniaCLI's socket, mounted read only into the Odoo service
# only (never a CAD one: it is a desktop its user has a terminal in), and
# the group the Odoo service runs with, which may connect to it
CHANNEL_SOURCE = "./run"
CHANNEL_MOUNT = f"{CHANNEL_SOURCE}:/run/omniacli:ro"
CHANNEL_GROUP = re.compile(r"\d{1,9}")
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
    # it has CAD services: made only where workspaces.cad_services allows it
    cad: bool = False
    # the service that publishes HTTP_PORT, when it is not Odoo (a proxy in
    # front of it): the one the HTTP port check asks for its port 8069
    web_service: str = ""
    # [{name, url, branch}] cloned into each role's addons when it is made
    repositories: list[dict] = field(default_factory=list)
    # the gid the Odoo service runs with: set, each role has the machine
    # channel's folder (CHANNEL_SOURCE), which only that group may enter
    channel_group: str = ""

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

    def values(self, given: dict) -> dict[str, str]:
        """The fields' values, checked; a field not given takes its default."""
        unknown = set(given) - {f.name for f in self.fields}
        if unknown:
            raise TemplateError(f"{self.name} has no field {', '.join(sorted(unknown))}")
        return {f.name: f.check(given.get(f.name)) for f in self.fields}

    def to_dict(self) -> dict:
        return {"name": self.name, "label": self.label, "version": self.version,
                "fields": [{"name": f.name, "label": f.label, "default": f.default, "choices": f.choices,
                            "pattern": f.pattern} for f in self.fields],
                "parameters": [p.to_dict() for p in self.parameters], "cad": self.cad}


def load_template(folder: Path) -> Template:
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
        if not FIELD_NAME.fullmatch(key) or key in (*GENERATED, *CAD_GENERATED, CAD_SUBNET):
            raise TemplateError(f"{name}: {key!r} is not a field name (A-Z 0-9 _, not "
                                f"{', '.join((*GENERATED, *CAD_GENERATED, CAD_SUBNET))})")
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
    repositories = []
    for item in meta.get("repositories") or []:
        item = item if isinstance(item, dict) else {}
        repo = {key: str(item.get(key) or "") for key in ("name", "url", "branch")}
        if not repository_ok(**repo) or repo["name"] in (r["name"] for r in repositories):
            raise TemplateError(f"{name}: repository {repo} is not {{name, url https://, branch}} (once)")
        repositories.append(repo)
    channel_group = str(meta.get("channel_group") or "")
    if channel_group and not CHANNEL_GROUP.fullmatch(channel_group):
        raise TemplateError(f"{name}: channel_group {channel_group!r} is not a gid")
    template = Template(
        folder=folder, name=name, label=str(meta.get("label") or name), version=str(meta.get("version") or ""),
        odoo_service=str(meta.get("odoo_service") or "odoo"), db_service=str(meta.get("db_service") or "db"),
        addons_path=[str(p) for p in meta.get("addons_path") or []],
        customer_addons=str(meta.get("customer_addons") or ""), data=data, fields=fields,
        compose=(folder / "compose.yaml").read_text(encoding="utf-8"),
        conf=(folder / "odoo.conf.in").read_text(encoding="utf-8"), parameters=parameters,
        web_service=str(meta.get("web_service") or ""), repositories=repositories,
        channel_group=channel_group)
    found = check_compose(template)
    if found:
        raise TemplateError(f"{name}: its compose.yaml is refused:\n  " + "\n  ".join(found))
    services = yaml.safe_load(template.compose)["services"]
    template.cad = any(is_cad(svc) for svc in services.values())
    return template


def repository_ok(name: str, url: str, branch: str) -> bool:
    """A repository's name, https address and branch, as OmniaCLI clones them."""
    return bool(REPOSITORY.fullmatch(name) and REPOSITORY_URL.fullmatch(url) and ".." not in url
                and BRANCH.fullmatch(branch) and not branch.startswith(("-", "/")) and ".." not in branch)


def cad_secrets() -> dict[str, str]:
    """CAD_GENERATED of a new instance."""
    password = new_password()
    return {"CAD_PASSWORD": password,
            "CAD_AUTH": "Basic " + base64.b64encode(f"{CAD_USER}:{password}".encode()).decode()}


def is_cad(service: dict) -> bool:
    """Whether a service of a compose file is a CAD one (CAD_LABEL), its
    labels a mapping or a list of key=value."""
    labels = service.get("labels") or {}
    if isinstance(labels, list):
        labels = dict(str(item).partition("=")[::2] for item in labels)
    return isinstance(labels, dict) and str(labels.get(CAD_LABEL[0], "")) == CAD_LABEL[1]


def cad_type(service: dict) -> str:
    """Which CAD a CAD service is (CAD_TYPE_LABEL), "" when it does not say."""
    labels = service.get("labels") or {}
    if isinstance(labels, list):
        labels = dict(str(item).partition("=")[::2] for item in labels)
    return str(labels.get(CAD_TYPE_LABEL, "")) if isinstance(labels, dict) else ""


def _limit_values(template: Template, value) -> list[str]:
    """What a limit of a CAD service may be: its own value, or, when it is
    ${FIELD}, the field's choices; [] when that says nothing."""
    text = str(value if value is not None else "")
    name = VARIABLE.fullmatch(text)
    if name is None:
        return [text]
    return next((f.choices for f in template.fields if f.name == name.group(1)), [])


def _cpus_ok(value: str) -> bool:
    return bool(CAD_CPUS.fullmatch(value)) and CAD_CPUS_RANGE[0] <= float(value) <= CAD_CPUS_RANGE[1]


def _memory_ok(value: str) -> bool:
    match = CAD_MEMORY.fullmatch(value)
    size = int(match.group(1)) * (1024 if match.group(2) == "g" else 1) if match else 0
    return CAD_MEMORY_RANGE_MB[0] <= size <= CAD_MEMORY_RANGE_MB[1]


def cad_problems(where: str, service: dict, template: Template) -> list[str]:
    """What a CAD service has more than the others, checked."""
    found = []
    for key, ok, what in (
            ("cpus", _cpus_ok, f"a number, {CAD_CPUS_RANGE[0]} to {CAD_CPUS_RANGE[1]}"),
            ("mem_limit", _memory_ok, f"<n>m or <n>g, {CAD_MEMORY_RANGE_MB[0]}m to {CAD_MEMORY_RANGE_MB[1] // 1024}g")):
        values = _limit_values(template, service.get(key))
        if not values or not all(ok(v) for v in values):
            found.append(f"{where}.{key}: required, {what}, or a field whose choices are")
    if service.get("memswap_limit") != service.get("mem_limit"):
        found.append(f"{where}.memswap_limit: must be as mem_limit (no swap)")
    if service.get("networks") != [CAD_NETWORK]:
        found.append(f"{where}.networks: must be [{CAD_NETWORK}], the network with no way out")
    if not isinstance(service.get("read_only", False), bool):
        found.append(f"{where}.read_only: true or false")
    if "shm_size" in service:
        match = CAD_SHM.fullmatch(str(service["shm_size"]))
        size = int(match.group(1)) * (1024 if match.group(2) == "g" else 1) if match else None
        if size is None or not 1 <= size <= CAD_SHM_MAX_MB:
            found.append(f"{where}.shm_size: <n>m or <n>g, up to {CAD_SHM_MAX_MB}m")
    devices = service.get("devices", [])
    if not isinstance(devices, list) or not set(map(str, devices)) <= CAD_DEVICES:
        found.append(f"{where}.devices: only {', '.join(sorted(CAD_DEVICES))}")
    return found


# the folders of an instance that are its roles' (workspacehelper.ROLES)
ROLE_FOLDERS = ("production", "test")


def reaches_channel(source: str) -> bool:
    """Whether a mount's source (MOUNT) holds a role's channel folder:
    ./run, a folder of the role itself, or a role's run or whole folder
    through ../ (as ../test/run, ../test)."""
    parts = [p for p in source.rstrip("/").split("/") if p not in ("", ".")]
    if source.startswith("../"):
        parts = parts[1:]
        if not parts or parts[0] not in ROLE_FOLDERS:
            return False
        parts = parts[1:]
    return not parts or parts[0] == CHANNEL_SOURCE[2:]


def check_compose(template: Template) -> list[str]:
    """Why the template's compose.yaml may not be run as root; [] when it may."""
    found = []
    try:
        data = yaml.safe_load(template.compose)
    except yaml.YAMLError as exc:
        return [f"not YAML: {exc}"]
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
        return ["no services"]
    has_cad = any(isinstance(svc, dict) and is_cad(svc) for svc in data["services"].values())
    known = {*GENERATED, *((*CAD_GENERATED, CAD_SUBNET) if has_cad else ()), *(f.name for f in template.fields)}
    for name in VARIABLE.findall(template.compose):
        if name not in known:
            found.append(f"${{{name}}} is neither a field nor one OmniaCLI makes")
    found += [f"{key}: not allowed (only {', '.join(sorted(TOP_KEYS))})" for key in data if key not in TOP_KEYS]
    networks = CAD_NETWORKS if has_cad else NETWORKS
    if data.get("networks") != networks:
        found.append("networks: must be exactly default with ipam.config [subnet: ${SUBNET}]"
                     + (f" and {CAD_NETWORK}, internal: true, with [subnet: ${{CAD_SUBNET}}]" if has_cad else ""))
    for svc_name, svc in data["services"].items():
        where = f"services.{svc_name}"
        if not isinstance(svc, dict):
            found.append(f"{where}: not a mapping")
            continue
        cad = is_cad(svc)
        allowed = SERVICE_KEYS | CAD_KEYS if cad else SERVICE_KEYS
        found += [f"{where}.{key}: not allowed" for key in svc if key not in allowed]
        if cad:
            found += cad_problems(where, svc, template)
            if not CAD_TYPE.fullmatch(cad_type(svc)):
                found.append(f"{where}.labels: {CAD_TYPE_LABEL} must say which CAD it is (a-z 0-9 _ -)")
            if svc_name in (template.odoo_service, template.db_service, template.web_service):
                found.append(f"{where}: Odoo, its database and its web service are no CAD services")
        elif "networks" in svc:
            joined = svc["networks"]
            if joined not in (["default"], ["default", CAD_NETWORK]) or not set(joined) <= set(networks):
                found.append(f"{where}.networks: only [{', '.join(networks)}]")
            elif CAD_NETWORK in joined and svc_name == template.db_service:
                found.append(f"{where}.networks: the database is not for the CADs' network")
        if svc.get("cgroup_parent") != CGROUP_PARENT:
            found.append(f"{where}.cgroup_parent: must be {CGROUP_PARENT} (the workspace's CPU and memory)")
        if svc.get("security_opt") != SECURITY_OPT:
            found.append(f"{where}.security_opt: must be {SECURITY_OPT}")
        if svc.get("cap_drop") != CAP_DROP:
            found.append(f"{where}.cap_drop: must be {CAP_DROP}")
        if svc.get("read_only") is not True and not cad:
            found.append(f"{where}.read_only: must be true (what is written goes on the workspace's disk)")
        tmpfs = svc.get("tmpfs") or []
        if not isinstance(tmpfs, list) or not all(isinstance(t, str) and TMPFS.fullmatch(t) for t in tmpfs):
            found.append(f"{where}.tmpfs: only <path>:size=<n>m")
        added = svc.get("cap_add") or []
        if not isinstance(added, list) or not set(map(str, added)) <= CAP_ADD:
            found.append(f"{where}.cap_add: only {', '.join(sorted(CAP_ADD))}")
        limit = svc.get("pids_limit")
        if type(limit) is not int or not PIDS_LIMIT[0] <= limit <= PIDS_LIMIT[1]:
            found.append(f"{where}.pids_limit: a number, {PIDS_LIMIT[0]} to {PIDS_LIMIT[1]}, is required")
        for port in svc.get("ports") or []:
            if not (isinstance(port, str) and PORT.fullmatch(port)):
                found.append(f"{where}.ports: {port!r} is not 127.0.0.1:${{VARIABLE}}:<port>")
        for mount in svc.get("volumes") or []:
            match = MOUNT.fullmatch(mount) if isinstance(mount, str) else None
            if match is None:
                found.append(f"{where}.volumes: {mount!r} is not ./<folder>:<path>[:ro] or ../<folder>:<path>[:ro]")
                continue
            source = match.group(1)
            parts = source.split("/")
            if ".." in parts[1:] or (parts[0] == ".." and len(parts) < 2):
                found.append(f"{where}.volumes: {source} leaves the instance's folder")
            under = source.rstrip("/")
            if reaches_channel(source):
                if svc_name != template.odoo_service or mount != CHANNEL_MOUNT or not template.channel_group:
                    found.append(f"{where}.volumes: {source} holds the machine channel: only {CHANNEL_MOUNT}, "
                                 f"in {template.odoo_service}, with channel_group in template.json")
            if (source.startswith("../") or any(under == top or under.startswith(top + "/")
                                                for top in ("./config", "./addons"))) and not match.group(3):
                found.append(f"{where}.volumes: {source} must be mounted read only (:ro)")
        logging = svc.get("logging") or {}
        options = logging.get("options") or {} if isinstance(logging, dict) else {}
        if not (isinstance(logging, dict) and logging.get("driver") == "json-file"
                and options.get("max-size") and options.get("max-file")):
            found.append(f"{where}.logging: json-file with max-size and max-file is required")
    if "DB_SUPER_PASSWORD" in str((data["services"].get(template.odoo_service) or {}).get("environment")):
        found.append(f"services.{template.odoo_service}: the database's superuser password is not for Odoo")
    if template.odoo_service not in data["services"] or template.db_service not in data["services"]:
        found.append(f"services {template.odoo_service} and {template.db_service} are required")
    if template.channel_group and CHANNEL_MOUNT not in ((data["services"].get(template.odoo_service) or {})
                                                        .get("volumes") or []):
        found.append(f"services.{template.odoo_service}: channel_group needs the volume {CHANNEL_MOUNT}")
    if template.web_service and template.web_service not in data["services"]:
        found.append(f"web_service {template.web_service} is not a service")
    for name in CAD_GENERATED:
        if name in str((data["services"].get(template.db_service) or {}).get("environment")):
            found.append(f"services.{template.db_service}: {name} is not for the database")
    for name in PLACEHOLDER.findall(template.conf):
        if name not in CONF_PLACEHOLDERS:
            found.append(f"odoo.conf.in: {{{{{name}}}}} is not one of {', '.join(CONF_PLACEHOLDERS)}")
    return found


def env_text(values: dict[str, str]) -> str:
    """.env: KEY=value per line, the values already checked."""
    for key, value in values.items():
        if not FIELD_NAME.fullmatch(key) or not VALUE.fullmatch(value):
            raise TemplateError(f"{key}: not a value for .env")
    return "".join(f"{key}={value}\n" for key, value in values.items())


def conf_text(template: Template, database: str, admin_password: str, customer_repos: list[str],
              parameters: dict | None = None, debug: bool = False) -> str:
    """The Odoo configuration: the image's addons, then the customer's
    repositories; then the editable parameters (checked: parameter_values)
    and, with debug, log_level = debug."""
    addons = [*template.addons_path,
              *(f"{template.customer_addons}/{repo}" for repo in customer_repos if template.customer_addons)]
    values = {"ADDONS_PATH": ",".join(addons), "DB_NAME": database, "ADMIN_PASSWD": admin_password}
    text = PLACEHOLDER.sub(lambda m: values[m.group(1)], template.conf)
    lines = []
    for name, value in (parameters or {}).items():
        param = template.parameter(name)
        if param is not None and not (param.type in ("text", "password") and value == ""):
            lines.append(f"{name} = {param.conf_value(value)}")
    if debug:
        lines.append("log_level = debug")
    if lines:
        text = text.rstrip("\n") + "\n; the parameters set on the workspace's page\n" + "\n".join(lines) + "\n"
    return text


def new_password() -> str:
    return secrets.token_urlsafe(24)


def version_key(version: str) -> tuple:
    """2026.1.10 after 2026.1.9; a version not of numbers comes first."""
    parts = str(version).split(".")
    return tuple(int(p) for p in parts) if all(p.isdigit() for p in parts) else ()


def available(folders: list[Path]) -> dict[str, Template]:
    """The templates of folders: of two with one name (the package's and a
    downloaded one) the higher version, the first folder's when equal; a
    folder that is not a valid template is left out."""
    found: dict[str, Template] = {}
    for base in folders:
        if not base.is_dir():
            continue
        for folder in sorted(base.iterdir()):
            if not folder.is_dir() or folder.is_symlink():
                continue
            try:
                template = load_template(folder)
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
