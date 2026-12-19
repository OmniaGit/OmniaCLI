# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The OmniaCLI web application."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime
import fnmatch
import functools
import hashlib
import hmac
import importlib.metadata
import importlib.util
import json
import markupsafe
import logging
import os
import pwd
import re
import secrets
import shlex
import shutil
import socket
import tempfile
import time
import zipfile
from dataclasses import asdict
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import jinja2
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketException, status
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect, HTTPConnection

from . import (backupchoices, buildhistory, buildinputs, builds, buildlinks, buildsources, checks, private, restoreroom, consumer, disks, gitcredentials, linkcopy, listgroups, ops, packages, plugins, pluginstore, puller, publisher,
               sandboxops, schedules, selflog, sqldump, sshlinks, shell, stacktemplates, templatestore, tunnel, vbox, virtualmachines, vmshares, sharefiles, sharesync,
               uploads, workspacehelper, workspaceops)
from .accesslog import AccessLog
from .diskhistory import DiskHistory, DiskRecorder
from .auth import ROLES as ACCESS_ROLES
from .auth import WORKSPACE_ROLE, Authenticator, Principal, hash_password, hash_token, new_token, verify_password
from .config import check_parents
from .config import (
    PUBLISHED_COMMANDS,
    PULLER_FILE_MIB,
    PULLER_KEEP_HOURS,
    ROLES,
    STAGES,
    SANDBOX_MB_LIMITS,
    USER_EMAIL,
    SERVER_NAME,
    MACHINE_DEVELOPMENT,
    SHELL_FONT_SIZE,
    SHELL_FONT_SIZES,
    TUNNEL_IDLE_HOURS,
    USER_ROLES,
    WORKSPACE_LIMITS,
    Access,
    CERTIFICATES,
    ConfigError,
    Instance,
    LinkAccess,
    LinkTarget,
    Settings,
    TEST_LABEL,
    TOKEN_DEFAULT_ROLE,
    WORKSPACE_NAME,
    Workspace,
    load_settings,
    matches,
    parse_link,
    parse_connection,
    parse_options,
    parse_publication,
    parse_puller,
    parse_demo,
    parse_servers,
    parse_workspaces,
    save_access,
    save_connections,
    save_links,
    save_options,
    save_publications,
    web_names,
    save_pullers,
    save_servers,
    save_workspaces,
    server_text,
    server_to_dict,
)
from . import vmcopy
from . import desktopstep, flows
from . import odoohelper, odooservers
from . import odoologins, odoologinsreader
from .jobs import KINDS, QUEUED, RUNNING, SUCCESS, Job, JobFailed, JobManager, filter_jobs
from .plugin_api import (ENTRY_POINT_GROUP, PLUGIN_API, VM_ENTRY_POINT_GROUP, VM_TYPE_API, ActionRefused, Host,
                         VmHost, VmShare, VmState, restore_fetched)
from .pullcrypto import new_key
from .links import LIST_TIMEOUT, LinkClients, describe_error, link_headers, proxy_websocket
from .logtail import read_since
from .metrics import Sampler
from .scheduler import AutoUpdater
from .sessions import BAN_AFTER, COOKIE, LIFETIME, LOCK, BanList, LoginLimiter, SessionStore


def _page_context(request: Request) -> dict:
    """In every template: prefix, the path the pages are served under (a
    linked instance's, empty otherwise), and what the caller may do."""
    user = getattr(request.state, "user", None)
    settings = getattr(request.app.state, "settings", None)
    return {
        "prefix": getattr(request.state, "prefix", ""),
        # the text size the consoles (logs, terminals) open with: the Options
        # page's, within its limits (_console.html)
        "console_font": settings.options.shell_font_size if settings else SHELL_FONT_SIZE,
        "console_font_sizes": SHELL_FONT_SIZES,
        "can_act": bool(user and user.can("developer")),
        # a shell of OmniaCLI's own user: not on a server, where the Shell
        # opens in the user's sandbox (sandboxhelper.py) and Claude not at all
        "own_user_shells": bool(settings and settings.machine == MACHINE_DEVELOPMENT),
        "sandbox_shells": bool(settings and settings.machine != MACHINE_DEVELOPMENT),
        # restart, start and stop: every role; an MCP token only reads
        "can_restart": bool(user and user.kind != "token"),
        "is_admin": bool(user and user.can("admin")),
        # a user of workspaces: none of the machine's menus and consoles
        "scoped": bool(user and user.scoped),
        # the workspaces whose users it manages (admin there)
        "my_workspaces": [ws for ws, role in user.workspaces if role == "admin"] if user and user.scoped else [],
        # a user who logged in with a password (not a token or a link)
        "account": user.name if user and user.kind == "user" else None,
        # in the footer of every page after the login
        "version": _version(),
        # the instances operated through a relay (consumer.py), in the menu
        "puller_connections": sorted(settings.connections) if settings else [],
        # a type of virtual machine usable here (VirtualBox...): the Virtual
        # machines page (virtualmachines.py, vbox.py)
        "virtual_machines": _vm_page_offered(),
    }


class _TemplateLoader(jinja2.BaseLoader):
    """The core's templates, and "<plugin>/<name>" from the templates_dir of
    a loaded plugin (looked up at every load: the plugins may be replaced)."""

    def __init__(self, core: Path):
        self.core = jinja2.FileSystemLoader(str(core))

    def get_source(self, environment, template):
        name, _, rest = template.partition("/")
        plugin = plugins.registry().get(name) if rest else None
        folder = plugin.templates_dir() if plugin is not None else None
        if folder is not None:
            return jinja2.FileSystemLoader(str(folder)).get_source(environment, rest)
        return self.core.get_source(environment, template)


_TEMPLATES = Jinja2Templates(
    env=jinja2.Environment(loader=_TemplateLoader(Path(__file__).parent / "templates"),
                           autoescape=jinja2.select_autoescape()),
    context_processors=[_page_context])
# a server row whose state ({role: run_state}) has an instance running
_TEMPLATES.env.tests["running_any"] = lambda state: "running" in (state or {}).values()
# the texts of a template shared with the branch that has the languages (i18n.py there): English here
_TEMPLATES.env.globals["_"] = lambda text, **values: text.format(**values) if values else text
# The OmniaSolutions "O" (Client2019 Setup/dist/images/omnia.ico, 355x280,
# centred on a transparent square); served without login, like any favicon.
_STATIC = Path(__file__).parent / "static"
# a value of a checklist field (backup_fields): a name, schema.table.column
_CHECKLIST_VALUE = re.compile(r"[A-Za-z0-9_.$:-]{1,200}")
# the terminal of the shell page: xterm.js 6.0.0 and its fit addon 0.11.0
# (npm @xterm/xterm and @xterm/addon-fit, MIT), served after the login
_STATIC_FILES = {"xterm.js": "text/javascript", "xterm.css": "text/css", "addon-fit.js": "text/javascript"}
# served without login: the icons, and the background of the login page
_PUBLIC_FILES = {"/favicon.ico": ("favicon.ico", "image/x-icon"),
                 "/icon-180.png": ("icon-180.png", "image/png"),
                 "/login-background.jpg": ("login-background.jpg", "image/jpeg")}
# what a linked instance sends: the path it serves our pages under, and the
# name of its user acting through the link
_PREFIX_HEADER = "x-omniacli-prefix"
_ON_BEHALF_HEADER = "x-omniacli-user"
# the role of that user there: a link acts with the lower of it and its own
_ROLE_CAP_HEADER = "x-omniacli-role-cap"
_PREFIX = re.compile(r"(/[A-Za-z0-9._~-]+)+")
_ON_BEHALF = re.compile(r"[A-Za-z0-9._@-]{1,64}")
# users, links and MCP tokens created from the web interface
_ACCESS_NAME = re.compile(r"[A-Za-z0-9._@-]{1,64}")
_MIN_PASSWORD = 8
# what the proxy of a link passes on, each way (never the caller's credentials,
# never the other instance's WWW-Authenticate: the browser would ask for them)
_LINK_REQUEST_HEADERS = ("content-type", "accept", "accept-language")
_LINK_RESPONSE_HEADERS = ("content-type", "content-disposition", "content-length",
                          "content-encoding", "location", "cache-control")
# the only routes a user of workspaces reaches (in_workspaces): its account,
# the lists (they show its workspaces' servers only), and what a server of
# its workspaces offers, with its role in that workspace. Not the consoles
# (a shell of this machine), the copy from a link, the tunnels, the
# machine's pages and the configuration.
WORKSPACE_ROUTES = frozenset({
    "/logout", "/account", "/api/account/password", "/static/{name}", "/x/{plugin}/static/{path:path}",
    "/", "/dashboard/servers", "/api/servers", "/api/metrics",
    "/jobs", "/jobs/{job_id}", "/jobs/{job_id}/stop", "/api/jobs", "/api/jobs/{job_id}",
    "/servers/{server}", "/servers/{server}/merge", "/servers/{server}/x/{plugin}/{action}",
    "/servers/{server}/{role}/pull", "/servers/{server}/{role}/pull-restart",
    "/api/servers/{server}/{role}/pull-preview",
    "/servers/{server}/{role}/restart", "/servers/{server}/{role}/start", "/servers/{server}/{role}/stop",
    "/servers/{server}/{role}/backup", "/api/servers/{server}/{role}/backups",
    "/backups/{server}/{role}/{name}", "/servers/{server}/{role}/x/{plugin}/{action}",
    "/servers/{server}/{role}/log", "/api/servers/{server}/{role}/log",
    # the logins of its Odoo's users (odoologins.py): its admins
    "/api/servers/{server}/{role}/logins",
    "/servers/{server}/demo/recreate", "/api/servers/{server}/demo/save",
    "/workspaces/{workspace}", "/api/workspaces/{workspace}/members/save",
    "/api/workspaces/{workspace}/members/delete", "/api/workspaces/{workspace}/instances/create",
    "/api/workspaces/{workspace}/instances/delete", "/api/workspaces/{workspace}/instances/left/remove",
    "/api/workspaces/{workspace}/web/save",
    "/api/workspaces/{workspace}/web/publish", "/api/workspaces/{workspace}/web/certificate",
    "/api/workspaces/{workspace}/credentials/save", "/api/workspaces/{workspace}/credentials/delete",
    "/api/workspaces/{workspace}/repositories/add", "/api/workspaces/{workspace}/repositories/remove",
    "/api/workspaces/{workspace}/parameters/save", "/api/workspaces/{workspace}/load",
})


_logger = logging.getLogger(__name__)


def _field_value(field, raw):
    """A posted parameter as its Field's kind wants it (a form posts text,
    a dialog's script JSON); ActionRefused when it cannot be one."""
    if field.kind == "checkbox":
        return raw not in (None, False, "", "0", "false", "off")
    if field.kind == "checklist":
        # the values ticked: a list (JSON), or one text of them separated by
        # commas (a form); not posted: None, nobody chose
        if raw is None:
            return None
        items = raw if isinstance(raw, list) else str(raw).split(",")
        values = [str(v).strip() for v in items if str(v).strip()]
        bad = [v for v in values if not _CHECKLIST_VALUE.fullmatch(v)]
        if bad:
            raise ActionRefused(f"{field.label}: {', '.join(bad)} is not a value of the list")
        return values
    if raw is None:
        # not posted (a script that leaves it out): its default
        raw = field.default
    text = "" if raw is None else str(raw).strip()
    if field.kind == "number":
        if text == "":
            if field.required:
                raise ActionRefused(f"{field.label}: a number is required")
            return None
        try:
            return int(text)
        except ValueError:
            raise ActionRefused(f"{field.label}: {text!r} is not a whole number") from None
    if field.required and not text:
        raise ActionRefused(f"{field.label} is required")
    if field.kind == "select" and text and text not in [str(value) for value, _ in field.choices]:
        raise ActionRefused(f"{field.label}: {text!r} is not one of the choices")
    return text


def _vm_page_offered() -> bool:
    return any(t.available() is None for t in plugins.vm_types().plugins.values())


def _field_dict(field) -> dict:
    """A Field for the server form's script."""
    return {"key": field.key, "label": field.label, "kind": field.kind, "default": field.default,
            "required": field.required, "placeholder": field.placeholder, "help": field.help,
            "choices": [list(c) for c in field.choices], "restart_types": list(field.restart_types),
            "disabled_placeholder": field.disabled_placeholder,
            "shown_with": field.shown_with, "threshold": field.threshold,
            "buttons": [{"label": b.label, "route": b.route, "title": b.title, "confirm": b.confirm,
                         "only_with_value": b.only_with_value} for b in field.buttons]}


@functools.lru_cache(maxsize=1)
def _version() -> str:
    """The installed package's version (read once: it changes only with a
    new install, which restarts OmniaCLI)."""
    try:
        return importlib.metadata.version("omniacli")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _same_origin(request: Request) -> bool:
    """Reject cross-site form posts: the browser may send the session cookie
    with them (SameSite=Strict should stop it; this does whatever the browser)."""
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return False
    return urlsplit(source).netloc == request.headers.get("host")


# what a request does not say in its path: never a password, a token or a key
_AUDIT_FIELDS = ("name", "role", "host", "server", "kind", "path")
# a machine OmniaCLI started for a command is shut down when no command
# came for this long after the last one
_VM_IDLE_SHUTDOWN = 600
# the builds of a recipe its row on the Jobs page shows (the API gives all)
HISTORY_ROWS = 10
# seconds a build waits before it looks again for a free build machine
_BUILD_WAIT = 15
# a machine held for a linked OmniaCLI's build: let go when no step of it ran for this long
_HOLD_LEASE = 30 * 60
# seconds between two looks of a build at its install jobs
_INSTALL_POLL = 1.0
# what a build's token reaches (its script's steps): the machines' list,
# a command or a program of one, the jobs it follows and stops
_BUILD_TOKEN_PATHS = re.compile(
    r"/api/virtual-machines(/[A-Za-z0-9._:-]+/(script|run/[a-z0-9_-]+))?|/api/jobs/[A-Za-z0-9-]+|/jobs/[A-Za-z0-9-]+/stop")
_AUDIT_MAX_BODY = 64 * 1024
# polled, or they change nothing: an access log full of them would hide the rest
# (a file a sync sends is logged by its route, with its path)
_NOT_AUDITED = re.compile(r"/logout|/api/pullers/[^/]+/producer|/api/servers/(check|branches)"
                          r"|/api/vm-shares/[^/]+/sync/put|/api/vm-copies/[^/]+/block")


async def _audit_target(request: Request) -> str:
    """ name=... role=... of a small JSON request, for the access log."""
    if "json" not in request.headers.get("content-type", ""):
        return ""
    length = request.headers.get("content-length", "")
    if not length.isdigit() or int(length) > _AUDIT_MAX_BODY:
        return ""
    try:
        body = json.loads(await request.body())
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    return "".join(f" {key}={body[key]}" for key in _AUDIT_FIELDS if isinstance(body.get(key), (str, int)))


# on the 401 of a browser without a session (not on a link's or a token's)
_LOGIN_HEADER = "X-OmniaCLI-Login"


def _referer_path(request: Request) -> str:
    """The page of this site a request was sent from, "/" otherwise."""
    referer = urlsplit(request.headers.get("referer", ""))
    if referer.netloc != request.headers.get("host"):
        return "/"
    return _next_path(referer.path + (f"?{referer.query}" if referer.query else ""))


def _next_path(value: str) -> str:
    """Where to go after the login: a path of this site only, never another site."""
    value = value or "/"
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value


def create_app(settings: Settings, link_transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    """link_transport replaces the network to the linked instances (tests)."""
    def link_hashes() -> dict[str, str]:
        return {name: link.token for name, link in settings.links.items()}

    authenticator = Authenticator(settings.users, settings.tokens, link_hashes())
    jobs = JobManager(settings.jobs_dir)
    gitcredentials.bind(settings)
    updater = AutoUpdater(settings, jobs)
    async def workspace_networks() -> dict[str, list[str]]:
        """{workspace: the networks of its projects}, from the root helper."""
        found = await workspaceops.space()
        networks: dict[str, list[str]] = {}
        for root in found.get("roots", []):
            networks.update(root.get("networks") or {})
        return networks

    sampler = Sampler(settings, networks=workspace_networks)
    # what the virtual machines use, for their rows on the Dashboard
    vm_sampler = virtualmachines.LoadSampler(
        lambda: virtualmachines.load(settings.virtual_machines_file, plugins.vm_types().plugins),
        lambda: plugins.vm_types().plugins)
    # the disks once a day, next to the jobs like the sessions
    disk_history = DiskHistory(settings.jobs_dir.parent / "disk_history.json")
    async def workspace_disks() -> list[dict]:
        """[{name, used, capacity}] of the workspaces' disks, from the root
        helper: capacity is disk_gb, or the image's size without one."""
        found = await workspaceops.space()
        result = []
        for ws in settings.workspaces.values():
            if not ws.storage or settings.storage_problem(ws):
                continue
            r = workspaceops.room(found, settings.workspaces, ws.storage, ws.name)
            capacity = workspaceops.limit_bytes(ws) or (r or {}).get("own_size", 0)
            if r is not None and capacity:
                result.append({"name": ws.name, "used": r["own_used"], "capacity": capacity})
        return result

    disk_recorder = DiskRecorder(settings, disk_history, workspaces=workspace_disks)
    # the logins of Odoo's users read from the instances' logs every 5 minutes (odoologins.py), kept apart,
    # KEEP_DAYS days, for the admins of the instance only
    odoo_logins = odoologins.LoginArchive(settings.jobs_dir.parent / "logins")
    logins_reader = odoologinsreader.LoginsReader(settings, odoo_logins)
    link_clients = LinkClients(link_transport)
    # the links through SSH: their ssh -L, and OmniaCLI's key, next to the links file
    ssh_tunnels = sshlinks.SshTunnels((settings.links_file or settings.servers_file).parent / "ssh")
    # the pullers of relays this one is a consumer of: their state next to the jobs
    consumers = consumer.Consumers(settings, link_clients, settings.jobs_dir.parent / "connections")
    # the scheduled actions; a schedules file that cannot be read is shown on
    # their page, and OmniaCLI starts without them
    scheduler = schedules.Scheduler(settings, jobs, link_clients,
                                    schedules.ScheduleHistory(settings.jobs_dir.parent / "schedule_history.json"),
                                    consumers)
    schedules_error = ""
    try:
        scheduler.load()
    except ConfigError as exc:
        schedules_error = str(exc)
    access_log = AccessLog(settings.logs_dir / "access.jsonl")
    # OmniaCLI's own log (selflog), shown to the admins
    own_log_file = settings.logs_dir / "omniacli.log"
    # the browsers' logins: next to the jobs, like the access log
    sessions = SessionStore(settings.jobs_dir.parent / "sessions.json")
    # the shells open now, by user: closed when the user is disabled or deleted
    live_shells = shell.LiveShells()
    tunnels = tunnel.TunnelManager(
        lambda: settings.options, link_headers,
        lambda user, detail: access_log.record("tunnel", "user", user, "", detail))
    limiter = LoginLimiter()
    # the addresses banned after too many locks of their logins: every
    # request of theirs refused until an admin unbans them
    bans = BanList(settings.jobs_dir.parent / "banned_ips.json")
    # the pullers this instance relays: their state next to the jobs
    pullers = puller.PullerHub(settings, settings.jobs_dir.parent / "pullers")
    # the token of each running build, given to its script: token -> the build job's id
    build_tokens: dict[str, str] = {}
    # where those scripts reach this OmniaCLI (cli.py serve sets it)
    self_url = os.environ.get("OMNIACLI_SELF_URL") or "http://127.0.0.1:8090"

    def build_of_token(token: str) -> str | None:
        """The running build job whose token this is."""
        found = None
        for known, job_id in list(build_tokens.items()):
            if hmac.compare_digest(known.encode(), token.encode()):
                found = job_id
        return found

    async def published_instance(inst: Instance) -> dict:
        """What the report of a publication says of its instance (publisher.py)."""
        return {"state": await run_state(inst), "busy": jobs.is_busy(inst.key), "restart": inst.restart.type,
                "backup_fields": [_field_dict(f) for f in inst.plugin.backup_fields()]}

    def published_backup_options(inst: Instance, params: dict) -> dict:
        return {f.key: _field_value(f, params.get(f.key)) for f in inst.plugin.backup_fields()}

    # the instances of this one published on a puller of a relay
    publications = publisher.Publisher(settings, jobs, sampler, disk_history, link_clients,
                                       settings.jobs_dir.parent / "publications", published_instance,
                                       published_backup_options, _version())

    def identify(request: HTTPConnection) -> Principal:
        # a WebSocket has no method: it is checked as a post (no token, same origin)
        method = request.scope.get("method", "WEBSOCKET")
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer":
            token = token.strip()
            name = authenticator.token_name(token)
            if name is not None:
                # an MCP client's token: it may read what its role allows (and
                # download backups); its actions go through the MCP tools only
                if method not in ("GET", "HEAD"):
                    raise HTTPException(status.HTTP_403_FORBIDDEN, "A token may only read")
                return Principal(name, settings.token_role(name), "token")
            build_id = build_of_token(token) if token else None
            if build_id is not None:
                # a build's script: its steps on the machine it took, nothing else
                if not _BUILD_TOKEN_PATHS.fullmatch(request.url.path):
                    raise HTTPException(status.HTTP_403_FORBIDDEN, "A build's token reaches only its machine's jobs")
                return Principal(f"build {build_id}", "admin", "build")
            name = authenticator.link_name(token)
            if name is None:
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token",
                                    headers={"WWW-Authenticate": "Bearer"})
            # a linked instance: no browser sends its token by itself, so no
            # cross-site check; it serves our pages under its own prefix
            prefix = request.headers.get(_PREFIX_HEADER, "")
            request.state.prefix = prefix if _PREFIX.fullmatch(prefix) else ""
            on_behalf = request.headers.get(_ON_BEHALF_HEADER, "")
            link = settings.links[name]
            role, acts_as = link.role, ""
            # bound to a user here who may log in: it acts with at most that
            # user's role too, and opens that user's sandbox; a user gone,
            # disabled or of workspaces only: the link as before, no sandbox
            if (link.user in settings.users and not settings.user_disabled(link.user)
                    and settings.user_role(link.user) in ACCESS_ROLES):
                acts_as = link.user
                own = settings.user_role(link.user)
                if ACCESS_ROLES.index(own) < ACCESS_ROLES.index(role):
                    role = own
            cap = request.headers.get(_ROLE_CAP_HEADER, "")
            if cap in ACCESS_ROLES and ACCESS_ROLES.index(cap) < ACCESS_ROLES.index(role):
                role = cap
            return Principal(name, role, "link", on_behalf if _ON_BEHALF.fullmatch(on_behalf) else "",
                             acts_as=acts_as)
        # a browser: the session of the login form
        name = sessions.user(request.cookies.get(COOKIE), settings.users)
        if name is None or settings.user_disabled(name):
            # marked, so the pages' scripts tell it from a link's or a token's 401
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Login required", headers={_LOGIN_HEADER: "required"})
        if method not in ("GET", "HEAD") and not _same_origin(request):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Cross-site request refused")
        role = settings.user_role(name)
        if role == WORKSPACE_ROLE:
            # its role is decided for each request (in_workspaces)
            return Principal(name, "user", workspaces=settings.memberships(name), scoped=True)
        return Principal(name, role)

    def in_workspaces(request: HTTPConnection, user: Principal) -> Principal:
        """A user of workspaces only reaches the routes of WORKSPACE_ROUTES,
        and of them only what is in its workspaces, with its role there; any
        other route is refused (a route added later is closed until it is
        listed there)."""
        route = request.scope.get("route")
        path = getattr(route, "path", None)
        params = request.scope.get("path_params") or {}
        allowed = path in WORKSPACE_ROUTES or (
            # a plugin's own routes, of an instance only
            path is not None and path.startswith("/x/") and "server" in params and "role" in params)
        if not allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Not open to the users of workspaces")
        if "server" in params:
            names = [str(params["server"])]
        elif "job_id" in params:
            job = jobs.get(str(params["job_id"]))
            if job is not None and job.workspace:
                # an instance created or removed: its server is not the workspace's before or after
                role = user.workspace_role(job.workspace)
                if role is None:
                    raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a workspace of yours")
                return dataclasses.replace(user, role=role)
            # a job of none of its servers is refused like one that does not exist
            names = job.servers if job is not None and job.servers else [""]
        elif "workspace" in params:
            role = user.workspace_role(str(params["workspace"]))
            if role is None:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a workspace of yours")
            return dataclasses.replace(user, role=role)
        else:
            # a list (Dashboard, jobs, account): it shows only its workspaces' servers
            return user
        roles = []
        for name in names:
            workspace = settings.workspace_of(name)
            role = user.workspace_role(workspace) if workspace else None
            if role is None:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a server of your workspaces")
            roles.append(role)
        # a job of several servers: the lowest of its roles there
        return dataclasses.replace(user, role=min(roles, key=ACCESS_ROLES.index))

    def visible_servers(user: Principal | None) -> set[str] | None:
        """The servers user may see: None, all of them (a user of the machine)."""
        if user is None or not user.scoped:
            return None
        mine = {ws for ws, _ in user.workspaces}
        return {srv for ws in settings.workspaces.values() if ws.name in mine for srv in ws.servers}

    def visible_jobs(user: Principal | None, found: list) -> list:
        """Of found, the jobs user may see: for a user of workspaces, those of
        its workspaces and those whose every server is in its workspaces."""
        shown = visible_servers(user)
        if shown is None:
            return found
        mine = {ws for ws, _ in user.workspaces}
        return [j for j in found if (j.workspace and j.workspace in mine) or (j.servers and set(j.servers) <= shown)]

    def current_user(request: HTTPConnection) -> Principal:
        ip = request.client.host if request.client else ""
        try:
            user = identify(request)
        except HTTPException as exc:
            # a wrong token; a missing session is no failure (the login form counts those)
            if exc.status_code == 401 and "bearer" in (exc.headers or {}).get("WWW-Authenticate", "").lower():
                method = request.scope.get("method", "WEBSOCKET")
                access_log.record("failed", "token", "", ip, f"{method} {request.url.path}"[:200])
            if isinstance(request, WebSocket):
                # refused before the handshake: the browser sees 403
                raise WebSocketException(1008, exc.detail) from None
            raise
        if user.kind != "user":
            # a link (with who acts there through it) or a token: a login is
            # its first request after a pause; a user's login is the form's
            access_log.seen(user.kind, user.name, ip, user.on_behalf)
        if user.scoped:
            try:
                user = in_workspaces(request, user)
            except HTTPException as exc:
                if isinstance(request, WebSocket):
                    raise WebSocketException(1008, exc.detail) from None
                raise
        request.state.user = user
        return user

    def needs(role: str):
        """A dependency: the caller, refused unless its role reaches role."""
        def check(user: Principal = Depends(current_user)) -> Principal:
            if not user.can(role):
                raise HTTPException(status.HTTP_403_FORBIDDEN, f"The {role} role is required")
            return user
        return check

    anyone, developer, admin = needs("user"), needs("developer"), needs("admin")

    if importlib.util.find_spec("mcp") is None:
        # the mcp SDK needs Python 3.10: no /mcp without it
        mcp_route, mcp_manager = None, None
    else:
        from .mcp_server import create_mcp

        # add_draft_server is defined further down, with the configuration's lock
        mcp_route, mcp_manager = create_mcp(settings, jobs, updater, sampler, authenticator, access_log,
                                            lambda name, data: add_draft_server(name, data),
                                            machines_of=lambda: machines_for_mcp(),
                                            machine_job=lambda *args, **kw: machine_job(*args, **kw),
                                            link_clients=link_clients)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        own_log = selflog.attach(own_log_file)
        _logger.warning("this machine is a %s: shells of OmniaCLI's own user %s", settings.machine,
                        "open" if settings.machine == MACHINE_DEVELOPMENT else "closed")
        for ws in settings.workspaces.values():
            if settings.storage_problem(ws):
                _logger.warning("workspace %s cannot be used: %s", ws.name, settings.storage_problem(ws))
        updater.start()
        scheduler.start()
        sampler.start()
        vm_sampler.start()
        disk_recorder.start()
        logins_reader.start()
        tunnels.start()
        ssh_tunnels.sync(settings.link_targets)
        pullers.start()
        publications.start()
        consumers.start()
        # not nullcontext(): it is an async context manager only from Python 3.10
        if mcp_manager:
            async with mcp_manager.run():
                yield
        else:
            yield
        await consumers.stop()
        await publications.stop()
        await pullers.stop()
        await tunnels.stop()
        await ssh_tunnels.close()
        await disk_recorder.stop()
        await logins_reader.stop()
        await sampler.stop()
        await vm_sampler.stop()
        await updater.stop()
        await scheduler.stop()
        await link_clients.close()
        selflog.detach(own_log)

    app = FastAPI(
        title="OmniaCLI",
        lifespan=lifespan,
        dependencies=[Depends(current_user)],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings, app.state.jobs, app.state.updater = settings, jobs, updater
    app.state.sampler = sampler
    app.state.disk_history, app.state.disk_recorder = disk_history, disk_recorder
    app.state.odoo_logins, app.state.logins_reader = odoo_logins, logins_reader
    app.state.access_log = access_log
    app.state.link_clients = link_clients
    app.state.tunnels = tunnels
    app.state.ssh_tunnels = ssh_tunnels
    app.state.pullers, app.state.publications, app.state.consumers = pullers, publications, consumers
    app.state.sessions, app.state.authenticator = sessions, authenticator
    app.state.live_shells = live_shells
    app.state.scheduler = scheduler
    app.state.bans = bans

    class RefuseBanned:
        """Every request of a banned address refused before anything else:
        a page, the API, a WebSocket (closed before its handshake)."""

        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            client = scope.get("client") if scope["type"] in ("http", "websocket") else None
            if client and bans.banned(client[0]):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                body = b"This address is banned after too many failed logins: an admin of OmniaCLI unbans it."
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
            await self.inner(scope, receive, send)

    @app.middleware("http")
    async def error_pages(request: Request, call_next):
        """An error a browser opens (a page, a link, a form's button) is a page
        of its own, not JSON; the API (/api/, also a link's) and the pages'
        scripts (fetch, which asks */*) keep the JSON they read."""
        response = await call_next(request)
        if (response.status_code < 400 or "text/html" not in request.headers.get("accept", "")
                or "/api/" in request.url.path
                # a script's call (a JSON body, an upload) reads JSON; a form's button or a page does not
                or (request.method not in ("GET", "HEAD") and not request.headers.get("content-type", "").startswith(
                    ("application/x-www-form-urlencoded", "multipart/form-data")) and request.headers.get("content-length", "0") != "0")
                or not response.headers.get("content-type", "").startswith("application/json")):
            return response
        body = b"".join([chunk async for chunk in response.body_iterator])
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            data = {}
        message = data.get("error") or data.get("detail") if isinstance(data, dict) else None
        if isinstance(message, list):
            # FastAPI's check of a request: the fields it refused
            message = "; ".join(f"{'.'.join(str(p) for p in m.get('loc', [])[1:])}: {m.get('msg', '')}"
                                for m in message if isinstance(m, dict))
        if not isinstance(message, str) or not message:
            message = body.decode("utf-8", "replace")[:500] or "No more is known."
        return error_page(request, response.status_code, message)

    def error_page(request: Request, code: int, message: str, title: str = "", more: tuple = ()):
        titles = {400: "Not done", 401: "Login required", 403: "Not allowed", 404: "Not found",
                  409: "Not now", 413: "Too big", 502: "No answer", 507: "No room"}
        return _TEMPLATES.TemplateResponse(request, "error.html", {
            "title": title or titles.get(code, "Error"), "message": message, "code": code,
            "path": request.url.path, "more": more}, status_code=code)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        # no page of OmniaCLI inside another site's frame (clickjacking)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.url.scheme == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    @app.middleware("http")
    async def audit_actions(request: Request, call_next):
        """Every request that changes something, by whoever passed the login,
        in the access log: a route added later is logged by itself."""
        if request.method in ("GET", "HEAD") or _NOT_AUDITED.fullmatch(request.url.path):
            return await call_next(request)
        target = await _audit_target(request)
        response = await call_next(request)
        user = getattr(request.state, "user", None)
        if user is not None:
            who = f" for {user.on_behalf}" if user.on_behalf else ""
            access_log.record("action", user.kind, user.name, request.client.host if request.client else "",
                              f"{request.method} {request.url.path}{target} -> {response.status_code}{who}"[:300])
        return response

    @app.exception_handler(StarletteHTTPException)
    async def to_login(request: Request, exc: StarletteHTTPException):
        """A browser without a session goes to the login form: a page it opens
        comes back after it; a form it sends (a button: Stop, Start, ...) is not
        sent again, the login goes back to the page the form was on."""
        if (exc.status_code == 401 and (exc.headers or {}).get(_LOGIN_HEADER)
                and "text/html" in request.headers.get("accept", "")
                and not request.headers.get("authorization")):
            if request.method == "GET":
                target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            else:
                target = _referer_path(request)
            return RedirectResponse(f"/login?next={quote(target)}", status.HTTP_303_SEE_OTHER)
        return await http_exception_handler(request, exc)

    async def public_file(request: Request):
        name, media_type = _PUBLIC_FILES[request.url.path]
        return FileResponse(_STATIC / name, media_type=media_type,
                            headers={"Cache-Control": "public, max-age=86400"})

    def login_page(request: Request, next_path: str, error: str = "", code: int = 200):
        return _TEMPLATES.TemplateResponse(request, "login.html", {"next": next_path, "error": error},
                                           status_code=code)

    async def login(request: Request):
        """The login form (GET) and its check (POST): a session cookie of
        LIFETIME, failed tries limited per address and user name."""
        if request.method == "GET":
            next_path = _next_path(request.query_params.get("next", "/"))
            known = sessions.user(request.cookies.get(COOKIE), settings.users)
            if known and not settings.user_disabled(known):
                return RedirectResponse(next_path, status.HTTP_303_SEE_OTHER)
            return login_page(request, next_path)
        if not _same_origin(request):
            return HTMLResponse("Cross-site login refused", status_code=403)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        name = (form.get("username") or [""])[0].strip()[:64]
        password = (form.get("password") or [""])[0]
        next_path = _next_path((form.get("next") or ["/"])[0])
        ip = request.client.host if request.client else ""
        wait = limiter.wait(ip, name)
        if wait:
            access_log.record("failed", "user", name, ip, f"too many failed logins: wait {wait} s")
            return login_page(request, next_path, f"Too many failed logins: try again in {wait} seconds.", 429)
        if not name or not await asyncio.to_thread(authenticator.check, name, password):
            access_log.record("failed", "user", name, ip, "login form")
            if limiter.failed(ip, name) and bans.ban(ip, name, f"its login locked {BAN_AFTER} times"):
                access_log.record("failed", "user", name, ip,
                                  f"address banned: its login locked {BAN_AFTER} times")
                _logger.warning("Address %s banned: its login locked %d times (last user name %r)",
                                ip, BAN_AFTER, name)
                return HTMLResponse("This address is banned after too many failed logins: an admin of "
                                    "OmniaCLI unbans it.", status_code=403)
            wait = limiter.wait(ip, name)
            if wait:
                return login_page(request, next_path, f"Wrong user name or password. Too many failed logins: "
                                  f"try again in {wait} seconds.", 401)
            return login_page(request, next_path, "Wrong user name or password.", 401)
        if settings.user_disabled(name):
            access_log.record("failed", "user", name, ip, "login form: the user is disabled")
            return login_page(request, next_path, "This user is disabled.", 403)
        limiter.succeeded(ip, name)
        access_log.record("login", "user", name, ip, "login form")
        response = RedirectResponse(next_path, status.HTTP_303_SEE_OTHER)
        set_session_cookie(request, response, sessions.create(name, settings.users[name]))
        return response

    def set_session_cookie(request: Request, response, token: str) -> None:
        response.set_cookie(COOKIE, token, max_age=LIFETIME, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", path="/")

    # Starlette routes: the app's login dependency does not apply to them
    for path in _PUBLIC_FILES:
        app.add_route(path, public_file, methods=["GET"])
    app.add_route("/login", login, methods=["GET", "POST"])

    @app.post("/logout")
    async def logout(request: Request, me: Principal = Depends(current_user)):
        sessions.drop(request.cookies.get(COOKIE))
        access_log.record("logout", me.kind, me.name, request.client.host if request.client else "")
        response = RedirectResponse("/login", status.HTTP_303_SEE_OTHER)
        response.delete_cookie(COOKIE, path="/")
        return response
    if mcp_route is not None:
        app.router.routes.append(mcp_route)  # its own bearer token check

    def get_instance(server: str, role: str, drafts: bool = False) -> Instance:
        instance = settings.instance(server, role, drafts)
        if instance is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No instance {server}/{role}")
        return instance

    def started(request: Request, job, query: str = "") -> RedirectResponse:
        return RedirectResponse(f"{prefix_of(request)}/jobs/{job.id}{query}", status.HTTP_303_SEE_OTHER)

    async def started_or_back(request: Request, job) -> RedirectResponse:
        """Start, stop and restart from a button: back to the page of the
        button (its form's next) instead of the job's page; that page shows
        the job running and its end."""
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        back = (form.get("next") or [""])[0]
        if back:
            return RedirectResponse(_next_path(back), status.HTTP_303_SEE_OTHER)
        return started(request, job)

    def prefix_of(request: HTTPConnection) -> str:
        return getattr(request.state, "prefix", "")

    def active_server(name: str):
        srv = settings.servers.get(name)
        if srv is None or not srv.active:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No active server {name}")
        return srv

    async def run_state(inst: Instance) -> str:
        """running, stopped or unknown (an init.d service, a unit not found)."""
        if inst.restart.type == "process":
            return run_state_of(inst, None)
        return run_state_of(inst, await ops.service_state(inst))

    def run_state_of(inst: Instance, state: str | None) -> str:
        """run_state of the instance from the service state already asked
        (ops.service_state; not asked for a process OmniaCLI starts)."""
        if inst.restart.type == "process":
            return "running" if ops.managed_pid(inst) else "stopped"
        if state in ("active", "activating", "reloading"):
            return "running"
        if state in ("inactive", "failed", "deactivating"):
            return "stopped"
        return "unknown"

    async def run_states(servers) -> dict[str, str]:
        """{instance key: run_state} of the servers' instances, asked together."""
        insts = [i for srv in servers for i in srv.instances.values()]
        return dict(zip([i.key for i in insts], await asyncio.gather(*(run_state(i) for i in insts))))

    def row_sort(production: str, child: str) -> str:
        """The order of a servers' list: a production, then its test and develop servers."""
        return f"{production.casefold()}\x00{child.casefold()}"

    async def remote_servers(me: Principal) -> list[dict]:
        """The servers of every link, as Dashboard rows: an error row for a
        link that does not answer. Only for a user who logs in here."""
        if me.kind != "user":
            return []

        async def one(link: LinkTarget) -> list[dict]:
            client = link_clients.client(link)
            if why := link_clients.unreachable(link):
                return [{"link": link.name, "error": why}]
            try:
                resp = await client.get(
                    "/api/servers", headers=link_headers(link, me.name, me.role), timeout=LIST_TIMEOUT)
                link_clients.answered(link)
                if resp.status_code != 200:
                    return [{"link": link.name, "error": f"answered {resp.status_code}"}]
                found = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                link_clients.answered(link, exc)
                return [{"link": link.name, "error": describe_error(exc)}]
            rows = []
            for srv in found:
                instances = srv.get("instances") or {}
                text = [link.name, srv["name"]]
                for inst in instances.values():
                    text += [inst.get("database", ""), inst.get("service", "")]
                    text += [f"{r['name']} {r['branch']}" for r in inst.get("repositories", [])]
                # an OmniaCLI of before says no stage: a production, or a test when it has only a test
                stage = str(srv.get("stage") or ("production" if "production" in instances or not instances
                                                 else "test"))
                parent = srv.get("parent") or None
                rows.append({
                    "link": link.name, "name": srv["name"], "label": f"{link.name} › {srv['name']}",
                    "base": f"/links/{link.name}",
                    "stage": stage, "parent": parent,
                    "sort": row_sort(f"{link.name} › {parent or srv['name']}", srv["name"] if parent else ""),
                    "roles": [r for r in ("production", "test") if r in instances],
                    "busy": {r: bool(i.get("busy")) for r, i in instances.items()},
                    # a linked OmniaCLI older than the state: no buttons
                    "state": {r: i["state"] for r, i in instances.items() if i.get("state")},
                    "restart": {r: i.get("restart", "") for r, i in instances.items()},
                    # its domain; an older OmniaCLI, or none set: localhost at its port
                    "web": {r: i.get("url") or f"http://localhost:{i['port']}"
                            for r, i in instances.items() if i.get("url") or i.get("port")},
                    "text": " ".join(text),
                })
            return rows

        found = await asyncio.gather(*(one(link) for link in usable_links(me).values()))
        return [row for rows in found for row in rows]

    async def server_sections(request: Request, q: str, me: Principal) -> dict:
        """The Dashboard's server table: this instance's live servers (a
        linked instance's are on its own Dashboard, opened from Linked),
        arranged by the groups of the servers list (listgroups.py); the list
        widget searches them (_list.html), q fills its search. A user of
        workspaces sees its workspaces' servers only, with no groups."""
        shown = visible_servers(me)
        live = [srv for srv in settings.active_servers() if shown is None or srv.name in shown]
        await mark_published()
        states = await run_states(live)
        rows = [
            {
                "link": "", "name": srv.name, "label": srv.name, "base": prefix_of(request),
                "stage": srv.stage, "parent": srv.parent,
                "sort": row_sort(srv.parent or srv.name, srv.name if srv.parent else ""),
                "workspace": settings.workspace_of(srv.name) or "",
                "roles": [r for r in ("production", "test") if r in srv.instances],
                "busy": {r: jobs.is_busy(i.key) for r, i in srv.instances.items()},
                "state": {r: states[i.key] for r, i in srv.instances.items()},
                "restart": {r: i.restart.type for r, i in srv.instances.items()},
                "web": {r: url for r, i in srv.instances.items() if (url := i.web_url)},
                "text": server_text(srv),
            }
            for srv in live
        ]
        groups = settings.groups.get("servers", []) if shown is None else []
        for row in rows:
            # the search finds a server by its workspace and its groups too
            row["text"] += " " + " ".join([row["workspace"], *group_names(groups, row["name"])])
        return {"rows": rows, "sections": listgroups.sections(rows, groups, lambda r: r["name"]),
                "total": len(rows), "q": q}

    def group_names(groups: list, key: str) -> list[str]:
        """The names of the groups that hold key, from the top down."""
        for group in groups:
            if group.contains(key):
                return [group.name, *group_names(group.groups, key)]
        return []

    def dashboard_vms() -> list[dict]:
        try:
            vms = virtualmachines.load(settings.virtual_machines_file, plugins.vm_types().plugins)
        except ConfigError:
            return []
        return [{"name": vm.name, "label": vm.label} for vm in sorted(vms.values(), key=lambda v: v.name.lower())]

    @app.get("/")
    async def index(request: Request, q: str = "", me: Principal = Depends(current_user)):
        """The Dashboard: this instance's servers, its workspaces (for its
        admins), the machine of each link (Linked), this machine, the jobs."""
        shown = visible_servers(me)
        context = await server_sections(request, q, me)
        links = sorted(usable_links(me)) if me.kind == "user" and shown is None else []
        linked = [{"name": n, "url": settings.link_targets[n].url} for n in links]
        context.update({
            # the load and disks of this machine: not for a user of
            # workspaces, who sees its own servers only
            "machine": shown is None,
            "machine_links": links,
            # the virtual machines' load (virtualmachines.LoadSampler): for the admins
            "dashboard_vms": dashboard_vms() if shown is None and me.can("admin") else [],
            "linked_sections": listgroups.sections(linked, settings.groups.get("links", []), lambda r: r["name"]),
            # the workspaces of this machine, as on the Workspaces page
            "dashboard_workspaces": workspace_rows() if shown is None and me.can("admin") else [],
            "jobs": visible_jobs(me, jobs.recent(len(jobs.jobs)))[:10],
            # a user of workspaces: the load of each of its workspaces instead
            "load_workspaces": sorted((ws, role) for ws, role in me.workspaces if ws in settings.workspaces) if me.scoped else [],
        })
        return _TEMPLATES.TemplateResponse(request, "index.html", context)

    @app.get("/dashboard/servers")
    async def dashboard_servers(request: Request, q: str = "", me: Principal = Depends(current_user)):
        """The Dashboard's server table again (a job started or ended)."""
        context = await server_sections(request, q, me)
        return _TEMPLATES.TemplateResponse(request, "_servers_part.html", context)

    @app.get("/servers/{server}")
    async def server_page(request: Request, server: str, view: str = "both"):
        srv = active_server(server)
        await mark_published()
        roles = [r for r in ("production", "test") if r in srv.instances]
        if view in srv.instances:
            roles = [view]
        elif view != "both":
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No instance {server}/{view}")
        shown = [srv.instances[r] for r in roles]
        me = request.state.user
        base = f"{prefix_of(request)}/servers/{srv.name}"
        buttons = {i.key: action_buttons(i, i.plugin, "instance", me, f"{base}/{i.role}") for i in shown}
        plugin = plugins.registry().get(srv.type)
        # the pair the server's actions work on: a test or develop server's with its parent's production
        pair = settings.paired(srv.name)
        server_buttons = action_buttons(pair or srv, plugin, "server", me, base)
        # each dialog of the plugin's own, drawn once
        dialogs = sorted({f"{b['plugin']}/{b['action'].dialog}"
                          for groups in [*buttons.values(), server_buttons]
                          for group in groups.values() for b in group if b["action"].dialog})
        statuses = await asyncio.gather(
            *(asyncio.gather(*(ops.repository_status(r) for r in i.repositories)) for i in shown)
        )
        # a systemd service: its ActiveState, None when unknown
        service_states = dict(zip([i.key for i in shown],
                                  await asyncio.gather(*(ops.service_state(i) for i in shown))))
        # Copy from link: for a user who logs in here, with the role it needs;
        # shown also without a usable link, disabled, saying how to get one
        from_link = {}
        for i in shown:
            # not for a user of workspaces: the links are the machine's
            if not (i.plugin.has_restore and me.kind == "user" and not me.scoped and me.can(from_link_role(i))):
                continue
            src = i.from_link
            if src is None:
                missing = ("No database from a link: "
                           + ("set 'Database from link' in the server's form (Edit)" if settings.link_targets
                              else "add a link on the Links page, then set 'Database from link' "
                                   "in the server's form (Edit)"))
                from_link[i.key] = {"disabled": missing}
                continue
            known = src.link in (settings.connections if src.is_puller else usable_links(me))
            from_link[i.key] = {
                "url": f"{base}/{i.role}/from-link", "link": src.link, "server": src.server,
                "role": src.role, "label": src.label, "puller": src.is_puller, "known": known,
                "database": str(i.plugin.describe(i).get("database") or i.key) if i.role == "production" else ""}
            if src.is_puller and not known:
                from_link[i.key]["disabled"] = (f"No puller connection {src.link} here: add it on the Pullers "
                                                "page, or change 'Database from link' in the server's form (Edit)")
            elif not known:
                from_link[i.key]["disabled"] = (f"No link {src.link} here: add it on the Links page, "
                                                "or change 'Database from link' in the server's form (Edit)")
        # Restore: for an admin who logs in here
        restore_file = {}
        for i in shown:
            if i.plugin.has_restore and me.kind == "user" and not me.scoped and me.can("admin"):
                restore_file[i.key] = {
                    "url": f"{base}/{i.role}/restore",
                    "upload": f"{prefix_of(request)}/api/servers/{srv.name}/{i.role}/backups/upload",
                    "backups": f"{prefix_of(request)}/api/servers/{srv.name}/{i.role}/backups"
                               + ("?dumps=1" if i.plugin.restores_sql else ""),
                    "sql": i.plugin.restores_sql,
                    "database": str(i.plugin.describe(i).get("database") or i.key) if i.role == "production" else ""}
        # Git pull: with more than one thing to pull, the dialog chooses which
        pull_choices = {}
        for i in shown:
            rows = [{"name": r.name, "label": r.name} for r in i.repositories]
            if i.package is not None:
                rows.append({"name": ops.PACKAGE_CHOICE, "label": f"package {i.package.name}"})
            if len(rows) > 1:
                pull_choices[i.key] = {
                    "key": i.key, "rows": rows,
                    "preview": f"{prefix_of(request)}/api/servers/{srv.name}/{i.role}/pull-preview"}
        return _TEMPLATES.TemplateResponse(
            request,
            "server.html",
            {
                "from_link": from_link,
                "pull_choices": pull_choices,
                "restore_file": restore_file,
                "restore_fields": [_field_dict(f) for f in plugin.restore_fields()] if plugin else [],
                "backup_fields": [_field_dict(f) for f in plugin.backup_fields()] if plugin else [],
                "server": srv,
                # a server with one instance (a test or develop server): that one, not "both"
                "view": view if view in srv.instances else (next(iter(srv.instances)) if len(srv.instances) == 1
                                                             else "both"),
                "instances": shown,
                "buttons": buttons,
                "server_buttons": server_buttons,
                # a server OmniaCLI made: its repositories changed on its page
                "made_here": odooservers.managed(srv),
                "repo_roles": {role: [{"name": r.name, "branch": r.branch} for r in inst.repositories]
                               for role, inst in srv.instances.items()},
                "dialogs": dialogs,
                "core_groups": core_groups,
                # the plugin's settings of each instance, as its fields name them
                "settings_rows": {i.key: settings_rows(i) for i in shown},
                "repo_status": {i.key: s for i, s in zip(shown, statuses)},
                "package_state": {i.key: packages.installed_state(i.package) for i in shown if i.package},
                "auto_state": updater.state,
                "busy": {i.key: jobs.is_busy(i.key) for i in (pair or srv).instances.values()},
                # merge: what goes into which production (None: no pair)
                "pair": pair,
                # New test / New develop on a production made here (None: not offered)
                "child_form": child_form(srv) if me.can("admin") and me.kind == "user" else None,
                # Delete server on a test or develop server made here
                "can_delete": (me.can("admin") and me.kind == "user" and odooservers.managed(srv)
                               and odooservers.can_delete(srv) is None),
                "parent": settings.servers.get(srv.parent) if srv.parent else None,
                "children": [{"name": c.name, "stage": c.stage, "status": c.status,
                              "web": c.test.web_url if c.test else None}
                             for c in settings.children(srv.name)],
                "busy_job": {i.key: jobs.running_on(i.key) for i in shown},
                # a demo server: its settings, next runs, last run and Recreate now
                "demo": demo_view(request, srv, me),
                # Odoo started by OmniaCLI: its pid, None when stopped
                "running": {i.key: ops.managed_pid(i) for i in shown if i.restart.type == "process"},
                "service_state": service_states,
                # running, stopped or unknown, as on the Dashboard: the web link off when stopped
                "run_state": {i.key: run_state_of(i, service_states[i.key]) for i in shown},
                "jobs": [j for j in jobs.recent(200) if any(k.startswith(f"{server}/") for k in j.instances)][:10],
            },
        )

    def demo_view(request: Request, srv, me: Principal) -> dict | None:
        """What the page of a demo server shows of its database made again."""
        if srv.stage != "demo" or srv.demo is None or srv.test is None:
            return None
        demo = srv.demo
        return {"cron": demo.cron, "modules": demo.modules, "demo_data": demo.demo_data, "language": demo.language,
                "next": [t.isoformat(sep=" ", timespec="minutes") for t in schedules.next_runs(demo.cron, 3)],
                "last": scheduler.demo_runs.get(srv.name),
                "database": str(srv.test.plugin.describe(srv.test).get("database") or srv.test.key),
                "url": f"{prefix_of(request)}/servers/{srv.name}/demo/recreate" if me.can("developer") else None,
                "save_url": f"{prefix_of(request)}/api/servers/{quote(srv.name)}/demo/save" if me.can("admin") else None}

    def settings_rows(inst: Instance) -> list[tuple]:
        """(label, value, kind) of the plugin's fields that apply to the instance."""
        values = inst.plugin.options_to_dict(inst.options)
        return [(f.label, values.get(f.key), f.kind) for f in inst.plugin.fields()
                if not f.restart_types or inst.restart.type in f.restart_types]

    @app.get("/api/info")
    async def info(user: Principal = Depends(current_user)):
        """What a linking instance checks: this version and the caller's role."""
        return {"app": "OmniaCLI", "version": _version(), "caller": str(user), "role": user.role}

    @app.get("/api/servers")
    async def server_list(request: Request):
        """The live servers, with what the Dashboard shows and filters on."""
        shown = visible_servers(request.state.user)
        live = [srv for srv in settings.active_servers() if shown is None or srv.name in shown]
        states = await run_states(live)
        return [
            {
                "name": srv.name,
                "type": srv.type,
                # what it is for, and the production it was made of (docs/environments.md)
                "stage": srv.stage,
                "parent": srv.parent,
                "instances": {
                    role: {
                        # the plugin's fields (Odoo: database)
                        **inst.plugin.describe(inst),
                        "service": inst.restart.service,
                        "repositories": [{"name": r.name, "branch": r.branch} for r in inst.repositories],
                        "busy": jobs.is_busy(inst.key),
                        "state": states[inst.key],
                        "restart": inst.restart.type,
                        "port": inst.plugin.web_port(inst),
                        # the domain set for it, None: none
                        "url": inst.domain,
                    }
                    for role, inst in srv.instances.items()
                },
            }
            for srv in live
        ]

    @app.get("/api/metrics")
    async def metrics(request: Request, since: int = 0, server: Optional[str] = None, machine_only: bool = False):
        """{cores, interval, machine: [points], instances: {key: {source, points}}};
        machine_only: no instances (the Dashboard's machine charts). A user
        of workspaces gets its instances only, and not the machine's load."""
        shown = visible_servers(request.state.user)
        data = {}
        for inst in [] if machine_only else settings.all_instances():
            if (server is None or inst.server == server) and (shown is None or inst.server in shown):
                data[inst.key] = {
                    "source": sampler.source.get(inst.key, ""),
                    "points": sampler.series(inst.key, since),
                }
        return {"cores": sampler.cores, "interval": 5,
                "machine": sampler.machine_series(since) if shown is None else [], "instances": data}

    @app.get("/api/disks")
    async def disk_space():
        """This machine's disks: size, free space, what is kept on each, and
        when each will be full (diskhistory.forecast)."""
        found = await disks.disks(settings)
        for disk in found:
            disk["forecast"] = disk_history.forecast_of(disk["mount"])
        return {"disks": found}

    @app.get("/api/disks/history")
    async def disk_history_json():
        """Every disk's daily points (up to three years) and its forecast,
        and the workspaces' disks the same way."""
        return {"disks": disk_history.series(), "workspaces": disk_history.workspace_series(settings.workspaces)}

    @app.get("/disks")
    async def disks_page(request: Request):
        """The history of this machine's disks, and when each will be full."""
        return _TEMPLATES.TemplateResponse(request, "disks.html", {})

    async def pull_choice(request: Request, instance: Instance) -> set[str] | None:
        """The repositories chosen in the pull dialog (fields repo, with
        chosen=1); None: all of them and the package (Pull all, a post with
        no body)."""
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        if (form.get("chosen") or [""])[-1] != "1":
            return None
        known = {r.name for r in instance.repositories} | (
            {ops.PACKAGE_CHOICE} if instance.package is not None else set())
        only = set(form.get("repo") or [])
        unknown = sorted(only - known)
        if unknown:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"{instance.key} has no repository {', '.join(unknown)}")
        if not only:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose at least one repository")
        return only

    def pull_title(what: str, instance: Instance, only: set[str] | None) -> str:
        if only is None:
            return f"{what} {instance.key}"
        names = [r.name for r in instance.repositories if r.name in only]
        if ops.PACKAGE_CHOICE in only:
            names.append(f"package {instance.package.name}")
        return f"{what} {instance.key} ({', '.join(names)})"

    @app.get("/api/servers/{server}/{role}/pull-preview")
    async def pull_preview(server: str, role: str, user: Principal = Depends(developer)):
        """The pull dialog's list: each repository with the commits not yet
        pulled (a git fetch), and the package."""
        return {"rows": await ops.pull_preview(get_instance(server, role))}

    @app.post("/servers/{server}/{role}/pull")
    async def action_pull(request: Request, server: str, role: str, user: Principal = Depends(developer)):
        instance = get_instance(server, role)
        only = await pull_choice(request, instance)
        return started(
            request,
            jobs.submit(
                pull_title("Git pull", instance, only),
                [instance.key],
                f"manual: {user}",
                lambda job: ops.pull(job, instance, only),
            )
        )

    @app.post("/servers/{server}/demo/recreate")
    async def action_demo_recreate(request: Request, server: str, user: Principal = Depends(developer)):
        """Recreate now: a demo server's database made again from nothing."""
        srv = active_server(server)
        if srv.stage != "demo" or srv.demo is None or srv.test is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"{server} is not a demo server")
        job = scheduler.fire_demo(srv, "manual", str(user))
        if job is None:
            return refuse(scheduler.demo_runs[srv.name]["message"])
        return started(request, job)

    @app.post("/api/servers/{server}/demo/save")
    async def demo_save(server: str, payload: dict = Body(...), user: Principal = Depends(admin)):
        """A demo server's settings changed (when, modules, demo data,
        language): the next database made again has them; with recreate,
        it is made again now."""
        async with config_lock:
            srv = active_server(server)
            if srv.stage != "demo" or srv.demo is None or srv.test is None:
                return refuse(f"{server} is not a demo server", status.HTTP_404_NOT_FOUND)
            try:
                demo = parse_demo(server, payload.get("demo"), srv.test.plugin)
            except ConfigError as exc:
                return refuse(str(exc))
            updated = dataclasses.replace(srv, demo=demo)
            error = await store({k: updated if k == server else v for k, v in settings.servers.items()})
            if error:
                return error
        if not payload.get("recreate"):
            return {"ok": True}
        job = scheduler.fire_demo(settings.servers[server], "manual", str(user))
        if job is None:
            return refuse("Saved, but the database is not made again now: "
                          + scheduler.demo_runs[server]["message"])
        return {"ok": True, "job": job.id}

    @app.post("/servers/{server}/{role}/pull-restart")
    async def action_pull_restart(request: Request, server: str, role: str, user: Principal = Depends(developer)):
        instance = get_instance(server, role)
        only = await pull_choice(request, instance)
        return started(
            request,
            jobs.submit(
                pull_title("Git pull and restart", instance, only),
                [instance.key],
                f"manual: {user}",
                lambda job: ops.pull_restart(job, instance, only=only),
            )
        )

    @app.post("/servers/{server}/{role}/restart")
    async def action_restart(request: Request, server: str, role: str, user: Principal = Depends(anyone)):
        instance = get_instance(server, role)
        return await started_or_back(
            request,
            jobs.submit(
                f"Restart {instance.key}",
                [instance.key],
                f"manual: {user}",
                lambda job: ops.restart(job, instance),
            )
        )

    @app.post("/servers/{server}/{role}/start")
    async def action_start(request: Request, server: str, role: str, user: Principal = Depends(anyone)):
        instance = get_instance(server, role)
        if instance.restart.type not in ("systemd", "compose", "process"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"Start is for a systemd service, a compose project or an {instance.plugin.label} "
                                "OmniaCLI starts itself")
        return await started_or_back(
            request,
            jobs.submit(
                f"Start {instance.key}",
                [instance.key],
                f"manual: {user}",
                lambda job: ops.start(job, instance),
            )
        )

    @app.post("/servers/{server}/{role}/stop")
    async def action_stop(request: Request, server: str, role: str, user: Principal = Depends(anyone)):
        instance = get_instance(server, role)
        if instance.restart.type not in ("systemd", "compose", "process"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"Stop is for a systemd service, a compose project or an {instance.plugin.label} "
                                "OmniaCLI starts itself")
        return await started_or_back(
            request,
            jobs.submit(
                f"Stop {instance.key}",
                [instance.key],
                f"manual: {user}",
                lambda job: ops.stop(job, instance),
            )
        )

    @app.get("/api/servers/{server}/{role}/backup/choices")
    async def backup_choices(server: str, role: str, key: str = "", user: Principal = Depends(developer)):
        """What the backup dialog opens with: the instance's last choice
        (remembered) and, for key, the rows of that checklist field."""
        instance = get_instance(server, role)
        remembered = backupchoices.load(backup_folder(instance))
        out = {"remembered": {"values": remembered.get("values") or {}, "shown": remembered.get("shown") or {},
                              "user": remembered.get("user"), "saved": remembered.get("saved")}}
        if key:
            field = next((f for f in instance.plugin.backup_fields() if f.key == key and f.kind == "checklist"), None)
            if field is None:
                return refuse(f"{instance.plugin.label} has no list {key} in its backup")
            try:
                found = await instance.plugin.backup_choices(instance, key)
                out.update(rows=found["rows"], total=found.get("total"), total_label=found.get("total_label"))
            except JobFailed as exc:
                return refuse(str(exc))
        return out

    @app.get("/api/servers/{server}/{role}/backup/estimate")
    async def backup_estimate(server: str, role: str, user: Principal = Depends(developer)):
        """What a backup of the instance would hold, for the previews of the
        dialogs (plugin_api.backup_estimate), with the rows of its lists the
        instance's last backup dialog ticks (backupchoices) and that choice."""
        instance = get_instance(server, role)
        try:
            found = await instance.plugin.backup_estimate(instance)
        except JobFailed as exc:
            return refuse(str(exc))
        remembered = backupchoices.load(backup_folder(instance))
        fields = {f.key: f for f in instance.plugin.backup_fields()}
        ticked = {}
        for key, rows in (found.get("lists") or {}).items():
            field = fields.get(key)
            threshold = fields.get(field.threshold) if field is not None and field.threshold else None
            megabytes = (remembered.get("values") or {}).get(field.threshold) if threshold else None
            if megabytes in (None, "") and threshold is not None:
                megabytes = threshold.default
            ticked[key] = backupchoices.ticked(rows, remembered, key, megabytes)
        return {**found, "ticked": ticked,
                "remembered": {"values": remembered.get("values") or {}, "shown": remembered.get("shown") or {},
                               "user": remembered.get("user"), "saved": remembered.get("saved")}}

    @app.get("/api/servers/{server}/{role}/restore/room")
    async def restore_room(server: str, role: str, user: Principal = Depends(developer)):
        """The disks a restore into the instance writes to, with their room
        (restoreroom.py)."""
        instance = get_instance(server, role)
        try:
            found = await instance.plugin.restore_room(instance)
        except JobFailed as exc:
            return refuse(str(exc))
        paths = {**(found.get("paths") or {}), "backups": str(backup_folder(instance))}
        return await restoreroom.room(paths, found.get("freed") or {}, found.get("notes") or [])

    @app.post("/servers/{server}/{role}/backup")
    async def action_backup(
        request: Request, server: str, role: str, download: bool = False,
        user: Principal = Depends(developer),
    ):
        instance = get_instance(server, role)
        raw, _ = await posted_params(request)
        try:
            options = {f.key: _field_value(f, raw.get(f.key)) for f in instance.plugin.backup_fields()}
        except ActionRefused as exc:
            return refuse(str(exc))
        chosen = [f.label for f in instance.plugin.backup_fields() if f.kind == "checkbox" and options[f.key]]
        if raw.get("remember"):
            # the dialog's choice: it opens with it next time, and the backups
            # without a dialog take its ticks (backupchoices)
            # a list not posted (its checkbox off) keeps its last ticks
            before = backupchoices.load(backup_folder(instance))
            values, shown = dict(options), {}
            for f in instance.plugin.backup_fields():
                if f.kind != "checklist":
                    continue
                if values[f.key] is None:
                    values[f.key] = (before.get("values") or {}).get(f.key)
                    shown[f.key] = (before.get("shown") or {}).get(f.key) or []
                else:
                    shown[f.key] = [v for v in str(raw.get(f"{f.key}__shown") or "").split(",") if v]
            backupchoices.save(backup_folder(instance), values, shown, user.name)

        async def action(job):
            dest = await ops.backup(job, instance, settings.backup_dir, options)
            job.result = {
                "file": dest.name,
                "size": dest.stat().st_size,
                "download": f"/backups/{instance.server}/{instance.role}/{dest.name}",
            }

        job = jobs.submit(
            f"Backup {instance.key}" + (" + download" if download else "")
            + (f" ({', '.join(chosen).lower()})" if chosen else ""),
            [instance.key],
            f"manual: {user}",
            action,
        )
        # the job page starts the download when the backup is ready
        return started(request, job, "?download=1" if download else "")

    def backup_folder(instance: Instance) -> Path:
        return settings.backup_dir / instance.server / instance.role

    @app.get("/api/servers/{server}/{role}/backups")
    async def backup_list(request: Request, server: str, role: str, dumps: bool = False):
        """The backup zips of the instance, newest first; with dumps the SQL
        dumps uploaded for a restore too (the restore dialog, the server
        page: a link's copy and the MCP list take zips only)."""
        instance = get_instance(server, role)
        folder = backup_folder(instance)
        found = [p for p in folder.iterdir() if p.is_file() and (
            p.suffix == ".zip" or (dumps and sqldump.is_dump_name(p.name)))] if folder.is_dir() else []
        files = sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)
        return [
            {
                "file": p.name,
                "size": p.stat().st_size,
                "time": int(p.stat().st_mtime),
                "download": f"{prefix_of(request)}/backups/{server}/{role}/{p.name}",
            }
            for p in files
        ]

    @app.get("/backups/{server}/{role}/{name}", dependencies=[Depends(developer)])
    async def backup_download(request: Request, server: str, role: str, name: str,
                              me: Principal = Depends(current_user)):
        # an admin also backs up draft servers (MCP), and downloads their backups
        instance = get_instance(server, role, drafts=me.can("admin"))
        folder = backup_folder(instance).resolve()
        path = (folder / name).resolve()
        # only a zip or a SQL dump directly in this instance's backup folder
        if not sqldump.RESTORE_NAME.fullmatch(name) or path.parent != folder or not path.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such backup")
        access_log.record("download", me.kind, me.name, request.client.host if request.client else "",
                          f"{instance.key}/{name}" + (f" for {me.on_behalf}" if me.on_behalf else ""))
        return FileResponse(path, media_type="application/sql" if sqldump.is_dump_name(name) else "application/zip",
                            filename=name)

    def from_link_role(instance: Instance) -> str:
        """Who may copy a linked instance's database into instance: a production
        is an admin's."""
        return "admin" if instance.role == "production" else "developer"

    @app.post("/servers/{server}/{role}/from-link")
    async def action_from_link(request: Request, server: str, role: str,
                               user: Principal = Depends(developer)):
        """Back up the instance's from_link there (or take one of its backups),
        download it into the instance's backups and restore it here."""
        instance = get_instance(server, role)
        src = instance.from_link
        if src is None or not instance.plugin.has_restore:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"{instance.key} has no database from a link")
        if user.kind != "user":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a user who logs in here may use a link")
        if not user.can(from_link_role(instance)):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                f"The {from_link_role(instance)} role is required for a production")
        link = None if src.is_puller else settings.link_targets.get(src.link)
        if link is not None and not may_use(link, user):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"The link {src.link} is not yours to use: "
                                "an admin adds you to its users (Links page)")
        if src.is_puller and src.link not in settings.connections:
            return refuse(f"No puller connection {src.link}: add it on the Pullers page, or change the server")
        if not src.is_puller and link is None:
            return refuse(f"No link {src.link}: add it on the Links page, or change the server")
        raw, _ = await posted_params(request)
        backup = str(raw.get("backup") or "").strip()
        if backup and src.is_puller:
            return refuse("A puller brings a new backup only")
        if backup and not linkcopy.BACKUP_NAME.fullmatch(backup):
            return refuse(f"{backup!r} is not the name of a backup zip")
        if instance.role == "production":
            # the database it replaces, typed
            expected = str(instance.plugin.describe(instance).get("database") or instance.key)
            if str(raw.get("confirm") or "").strip() != expected:
                return refuse(f"Type {expected} to replace the production database")
        try:
            options = {f.key: _field_value(f, raw.get(f.key)) for f in instance.plugin.restore_fields()}
            # the choices of a new backup there, asked as this instance's
            # plugin asks them (an OmniaCLI there without them backs up as usual)
            # (the checkboxes: the other fields come from the last backup
            # dialog of the instance there)
            backup_options = {} if backup else {
                f.key: _field_value(f, raw.get(f.key)) for f in instance.plugin.backup_fields()
                if f.kind == "checkbox"}
        except ActionRefused as exc:
            return refuse(str(exc))
        chosen = [f.label.lower() for f in instance.plugin.backup_fields()
                  if f.kind == "checkbox" and backup_options.get(f.key)]
        what = backup or "new backup" + (f" {', '.join(chosen)}" if chosen else "")
        if src.is_puller:
            connection = settings.connections[src.link]

            async def from_puller(job):
                progress = job.result["progress"] = {"steps": consumer.copy_steps(connection, instance.key),
                                                     "step": "backup", "done": 0, "total": 0}
                dest = await consumers.fetch_backup(job, connection.name, backup_folder(instance), progress,
                                                    backup_options, user.name)
                progress["step"] = "restore"
                await restore_fetched(job, instance, dest, options)

            job = jobs.submit(f"Copy from {src.label} to {instance.key} ({what})",
                              [instance.key], f"manual: {user}", from_puller)
            return {"job": job.id}
        headers = link_headers(link, user.name, user.role)

        async def action(job):
            # the steps, drawn by the job page as they go
            progress = job.result["progress"] = {
                "steps": [{"id": "backup", "label": f"Backup {backup}" if backup else "Backup",
                           "where": link.name},
                          {"id": "download", "label": "Transfer", "where": f"{link.name} → here"},
                          {"id": "restore", "label": "Restore", "where": instance.key}],
                "step": "backup", "done": 0, "total": 0,
            }
            dest = await linkcopy.fetch_backup(job, link_clients.client(link), link, headers, src,
                                               backup, backup_folder(instance), progress, backup_options)
            progress["step"] = "restore"
            await restore_fetched(job, instance, dest, options)

        job = jobs.submit(f"Copy from {src.label} to {instance.key} ({what})",
                          [instance.key], f"manual: {user}", action)
        return {"job": job.id}

    def _restorable(instance: Instance) -> Instance:
        if not instance.plugin.has_restore:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"{instance.key} cannot restore a backup")
        return instance

    @app.post("/api/servers/{server}/{role}/backups/upload")
    async def backup_upload(request: Request, server: str, role: str, name: str = "",
                            user: Principal = Depends(admin)):
        """A backup zip sent by the browser (the raw body), into the instance's
        backups, through a .part file: whole or absent. For a plugin with
        restores_sql, a plain SQL dump too, told by its head and kept with
        the name .sql (17.11.2026.bck: 17.11.2026.bck.sql). An admin's: what
        is restored runs in the database's tools (a dump.sql goes through
        psql)."""
        instance = _restorable(get_instance(server, role))
        if user.kind != "user":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a user who logs in here may upload a backup")
        name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(name).name)
        dump = instance.plugin.restores_sql and not name.endswith(".zip")
        given = name
        if dump:
            name = sqldump.stored_name(name)
        if not sqldump.RESTORE_NAME.fullmatch(name):
            return refuse("The file must be a .zip or a plain SQL dump" if instance.plugin.restores_sql
                          else "The file must be a .zip")
        folder = private.backup_folder(backup_folder(instance))
        dest = folder / name
        if dest.exists():
            return refuse(f"{name} is in the backups of {instance.key} already: choose it from the list",
                          status.HTTP_409_CONFLICT)
        length = request.headers.get("content-length", "")
        free = shutil.disk_usage(folder).free
        if length.isdigit() and free - int(length) < puller.MIN_FREE:
            return refuse(f"{name}: {free >> 20} MiB free here, not enough for {int(length) >> 20} MiB",
                          status.HTTP_507_INSUFFICIENT_STORAGE)
        handle, part_name = tempfile.mkstemp(dir=folder, prefix=f"{name}.", suffix=".part")
        part = Path(part_name)
        try:
            with os.fdopen(handle, "wb") as out:
                async for chunk in request.stream():
                    out.write(chunk)
            if dump:
                problem = sqldump.problem(part, given)
                if problem:
                    return refuse(problem)
            elif not zipfile.is_zipfile(part):
                return refuse(f"{name} is not a zip file")
            os.replace(part, dest)
        except ClientDisconnect:
            return refuse(f"{name}: the upload was interrupted")
        finally:
            part.unlink(missing_ok=True)
        return {"file": name}

    @app.post("/servers/{server}/{role}/restore")
    async def action_restore(request: Request, server: str, role: str, user: Principal = Depends(admin)):
        """Restore a zip of the instance's backups (made here or uploaded)
        into it, with the choices its plugin asks; or a SQL dump uploaded,
        for a plugin with restores_sql."""
        instance = _restorable(get_instance(server, role))
        if user.kind != "user":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a user who logs in here may restore a backup")
        raw, _ = await posted_params(request)
        name = str(raw.get("backup") or "").strip()
        if not sqldump.RESTORE_NAME.fullmatch(name):
            return refuse(f"{name!r} is not the name of a backup zip or SQL dump")
        if sqldump.is_dump_name(name) and not instance.plugin.restores_sql:
            return refuse(f"{instance.plugin.label} does not restore a SQL dump: a backup zip is asked")
        path = backup_folder(instance) / name
        if not path.is_file():
            return refuse(f"No backup {name} of {instance.key}", status.HTTP_404_NOT_FOUND)
        problem = instance.plugin.backup_problem(path)
        if problem:
            return refuse(problem)
        if instance.role == "production":
            # the database it replaces, typed
            expected = str(instance.plugin.describe(instance).get("database") or instance.key)
            if str(raw.get("confirm") or "").strip() != expected:
                return refuse(f"Type {expected} to replace the production database")
        try:
            options = {f.key: _field_value(f, raw.get(f.key)) for f in instance.plugin.restore_fields()}
        except ActionRefused as exc:
            return refuse(str(exc))
        job = jobs.submit(f"Restore {name} into {instance.key}", [instance.key], f"manual: {user}",
                          lambda job: instance.plugin.restore(job, instance, path, options))
        return {"job": job.id}

    @app.post("/servers/{server}/merge")
    async def action_merge(request: Request, server: str, user: Principal = Depends(admin)):
        # a test or develop server: into the production of its parent (docs/environments.md)
        srv = settings.paired(server)
        if srv is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"No server {server} with production and test"
            )
        return started(
            request,
            jobs.submit(
                f"Merge test to production {server}" if srv.production.server == server
                else f"Merge {server} into production {srv.production.server}",
                [srv.production.key, srv.test.key],
                f"manual: {user}",
                lambda job: ops.merge_to_production(job, srv, settings.backup_dir),
            )
        )

    # --- the plugins: their buttons on the server page, their routes -------

    # the core's own groups of buttons, which a plugin's action may join
    core_groups = ("service", "git", "backup")

    def action_buttons(target, plugin, scope: str, me: Principal, base: str) -> dict:
        """The plugin's actions the caller may run on target, by group:
        {group: [button]}, the core's groups first."""
        groups = {g: [] for g in core_groups}
        if me.kind == "token":
            return groups
        info = plugin.describe(target) if scope == "instance" else {}
        for action in plugin.actions():
            if action.scope != scope or not me.can(action.role) or not action.applies_to(target):
                continue
            groups.setdefault(action.group or plugin.name, []).append({
                "action": action, "plugin": plugin.name,
                "url": f"{base}/x/{plugin.name}/{action.id}",
                "confirm": action.confirm_of(target),
                "key": getattr(target, "key", getattr(target, "name", "")),
                "info": info,
                "dom_id": re.sub(r"[^A-Za-z0-9_-]", "-", f"act-{target_name(target)}-{plugin.name}-{action.id}"),
            })
        return groups

    def target_name(target) -> str:
        return getattr(target, "key", None) or target.name

    async def posted_params(request: Request) -> tuple[dict, bool]:
        """The parameters posted to an action: JSON (a dialog's script) or a
        form (a button, the core's dialog); True when JSON. No body: no
        parameters, answered as a form (a redirect), as the routes before the
        plugins' actions answered (test_deb.sh posts so)."""
        if request.headers.get("content-type", "").split(";")[0].strip() == "application/json":
            if not await request.body():
                return {}, False
            try:
                data = await request.json()
            except ValueError:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "The body is not JSON") from None
            if not isinstance(data, dict):
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "The body must be a JSON object")
            return data, True
        form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
        return {k: v[-1] for k, v in form.items()}, False

    async def run_action(request: Request, target, keys: list[str], plugin, name: str,
                         action_id: str, scope: str, user: Principal):
        if plugin is None or plugin.name != name:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"{target_name(target)} is not of type {name}")
        action = next((a for a in plugin.actions() if a.id == action_id and a.scope == scope), None)
        if action is None or not action.applies_to(target):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"{plugin.label} has no action {action_id} "
                                                           f"for {target_name(target)}")
        if not user.can(action.role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"The {action.role} role is required")
        raw, as_json = await posted_params(request)
        try:
            if action.params:
                params = {f.key: _field_value(f, raw.get(f.key)) for f in action.params}
            else:
                # a dialog of the plugin's own: what its script posted
                params = {k: v for k, v in raw.items() if k != "next"} if action.dialog else {}
            if action.prepare is not None:
                params = action.prepare(target, params)
        except ActionRefused as exc:
            return refuse(str(exc))
        job = jobs.submit(action.title_of(target, params), keys, f"manual: {user}",
                          lambda job: action.run(job, target, params))
        if as_json:
            return {"job": job.id}
        back = raw.get("next")
        if back:
            return RedirectResponse(_next_path(back), status.HTTP_303_SEE_OTHER)
        return started(request, job)

    @app.post("/servers/{server}/{role}/x/{plugin}/{action}")
    async def instance_action(request: Request, server: str, role: str, plugin: str, action: str,
                              user: Principal = Depends(current_user)):
        """An action of the plugin of the server, on one of its instances."""
        instance = get_instance(server, role)
        return await run_action(request, instance, [instance.key], instance.plugin, plugin, action,
                                "instance", user)

    @app.post("/servers/{server}/x/{plugin}/{action}")
    async def server_action(request: Request, server: str, plugin: str, action: str,
                            user: Principal = Depends(current_user)):
        """An action of the plugin of the server, on the whole server."""
        srv = active_server(server)
        # a test or develop server's actions work on it and its parent's production (copy production to test)
        srv = settings.paired(server) or srv
        return await run_action(request, srv, [i.key for i in srv.instances.values()],
                                plugins.registry().get(srv.type), plugin, action, "server", user)

    class AppHost(Host):
        """What a plugin's routes get from this application."""

        def __init__(self, plugin):
            self.plugin = plugin

        def needs(self, role: str):
            return needs(role)

        def instance(self, server: str, role: str) -> Instance:
            instance = get_instance(server, role)
            if instance.plugin is not self.plugin:
                raise HTTPException(status.HTTP_404_NOT_FOUND,
                                    f"{server} is not a server of type {self.plugin.name}")
            return instance

        def submit(self, request, title: str, keys: list[str], action):
            return jobs.submit(title, keys, f"manual: {request.state.user}", action)

        def backup_folder(self, instance: Instance) -> Path:
            return backup_folder(instance)

        def render(self, request, template: str, context: dict):
            return _TEMPLATES.TemplateResponse(request, f"{self.plugin.name}/{template}", context)

    @app.get("/x/{plugin}/static/{path:path}")
    async def plugin_static(plugin: str, path: str):
        """A file of a plugin's static_dir (before its router: it wins)."""
        found = plugins.registry().get(plugin)
        folder = found.static_dir() if found is not None else None
        if folder is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such file")
        folder = Path(folder).resolve()
        target = (folder / path).resolve()
        if folder not in target.parents or not target.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such file")
        return FileResponse(target)

    # a plugin whose router cannot be made keeps its servers and buttons,
    # without its routes; the Plugins page says why
    route_errors: dict[str, str] = {}
    app.state.plugin_route_errors = route_errors
    for plugin_name, plugin in plugins.registry().plugins.items():
        try:
            router = plugin.router(AppHost(plugin))
            if router is not None:
                app.include_router(router, prefix=f"/x/{plugin_name}")
        except Exception as exc:  # noqa: BLE001 - a plugin must not stop OmniaCLI
            route_errors[plugin_name] = f"{type(exc).__name__}: {exc}"
            _logger.warning("Plugin %s: its routes are not served: %s", plugin_name, route_errors[plugin_name])

    @app.get("/servers/{server}/{role}/log")
    async def log_page(request: Request, server: str, role: str):
        return _TEMPLATES.TemplateResponse(
            request, "log.html", {"instance": get_instance(server, role)}
        )

    @app.get("/api/servers/{server}/{role}/log")
    async def log_read(
        server: str, role: str, pos: Optional[int] = None, inode: Optional[int] = None
    ):
        """The log lines after pos (the last 300 when pos is missing)."""
        instance = get_instance(server, role)
        if instance.log_file is None:
            # compose: docker compose logs, pos is the time of the last line
            try:
                return await ops.compose_log(instance, pos)
            except ops.LogUnavailable as exc:
                return JSONResponse({"error": f"Cannot read {instance.log_label}: {exc}"}, status_code=404)
        try:
            return await asyncio.to_thread(read_since, instance.log_file, pos, inode)
        except OSError as exc:
            return JSONResponse({"error": f"Cannot read {instance.log_file}: {exc.strerror}"},
                                status_code=404)

    @app.get("/api/servers/{server}/{role}/logins")
    async def instance_logins(server: str, role: str, period: str = odoologins.DEFAULT_PERIOD,
                              me: Principal = Depends(current_user)):
        """The logins of an instance's Odoo over the period (24h, 7d, 30d, 90d): totals, by hour or day, who,
        from which address, the addresses with many failures, the last ones. Its admins only, the machine's or
        its workspace's, since a login and an address are a person's."""
        instance = get_instance(server, role)
        if not me.can("admin"):
            return JSONResponse({"error": "The logins of Odoo are read by the admins of the instance"}, status_code=403)
        if period not in odoologins.PERIODS:
            return JSONResponse({"error": f"The period is one of {', '.join(odoologins.PERIODS)}"}, status_code=400)
        now = time.time()
        events = await asyncio.to_thread(odoo_logins.events, instance.key, now - odoologins.PERIODS[period], now)
        return {"instance": instance.key, "read": logins_reader.covers(instance), "keep_days": odoo_logins.keep_days,
                **odoologins.stats(events, period, now)}

    @app.get("/omniacli/log", dependencies=[Depends(admin)])
    async def own_log_page(request: Request):
        return _TEMPLATES.TemplateResponse(request, "own_log.html", {"log_file": own_log_file})

    @app.get("/api/omniacli/log", dependencies=[Depends(admin)])
    async def own_log_read(pos: Optional[int] = None, inode: Optional[int] = None):
        """OmniaCLI's own log lines after pos (the last 300 when pos is missing)."""
        try:
            return await asyncio.to_thread(read_since, own_log_file, pos, inode)
        except FileNotFoundError:
            return {"lines": [], "pos": None, "inode": None, "rotated": False, "more": False}
        except OSError as exc:
            return JSONResponse({"error": f"Cannot read {own_log_file}: {exc.strerror}"}, status_code=404)

    @app.get("/jobs")
    async def job_list(request: Request, server: str = "", q: str = "", machine: str = "", kind: str = ""):
        """Every job kept, filtered by server, machine, kind and by text
        (title, started by, error, server)."""
        me = request.state.user
        found = visible_jobs(me, jobs.recent(len(jobs.jobs)))
        shown = visible_servers(me)
        names = sorted((set(settings.servers) if shown is None else shown) | {n for j in found for n in j.servers})
        machines = sorted({m for j in found for m in j.on_machines}, key=str.lower)
        found = filter_jobs(found, server, q, machine, kind)
        if me.role == "admin" and not me.scoped:
            try:
                machines = sorted(set(machines) | set(virtual_machines()), key=str.lower)
            except HTTPException:
                pass
        return _TEMPLATES.TemplateResponse(
            request, "jobs.html",
            {"jobs": found[:200], "total": len(found), "servers": names, "server": server, "q": q,
             "machines": machines, "machine": machine, "kinds": KINDS, "kind": kind},
        )

    @app.get("/recipes", dependencies=[Depends(admin)])
    async def recipes_page(request: Request):
        """The recipes with their versions, the git credentials of the builds
        and the upload destinations (Configure, Recipes)."""
        defined, defined_error = [], ""
        try:
            defined = build_rows()
        except HTTPException as exc:
            defined_error = str(exc.detail)
        return _TEMPLATES.TemplateResponse(
            request, "recipes.html",
            {"defined": defined, "defined_error": defined_error, "builds_file": settings.builds_file,
             "builds_credentials": builds_credentials(), "build_names": builds.NAMES,
             "upload_destinations": [d.public() for _, d in sorted(upload_destinations().items())]},
        )

    @app.get("/flows", dependencies=[Depends(admin)])
    async def flows_page(request: Request):
        """The flows, each drawn with its last run (Configure, Flows)."""
        return _TEMPLATES.TemplateResponse(request, "flows.html",
                                           {"flows": flow_rows(), "flows_file": flows_file()})

    @app.get("/jobs/{job_id}")
    async def job_page(request: Request, job_id: str):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such job")
        # a draft or deleted server has no page: its crumb goes to its jobs
        live = [srv.name for srv in settings.active_servers()]
        return _TEMPLATES.TemplateResponse(request, "job.html", {"job": job, "live": live})

    @app.post("/jobs/{job_id}/stop")
    async def job_stop(request: Request, job_id: str, user: Principal = Depends(admin)):
        """Stop a queued or running job (one that hangs or loops): its program
        is ended, what it did before stays done."""
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such job")
        if not jobs.stop(job_id, str(user)):
            raise HTTPException(status.HTTP_409_CONFLICT, f"The job is not running: it is {job.status}")
        return RedirectResponse(f"{prefix_of(request)}/jobs/{job.id}", status.HTTP_303_SEE_OTHER)

    @app.get("/api/jobs")
    async def jobs_json(request: Request, limit: int = 20):
        """The last jobs, without their logs, and the instances busy now: the
        Dashboard follows them (runners, end notices)."""
        me = request.state.user
        found = visible_jobs(me, jobs.recent(len(jobs.jobs)))[:min(max(limit, 1), 200)]
        running = visible_jobs(me, [j for j in jobs.jobs.values() if j.status == "running"])
        return {
            "jobs": [{"id": j.id, "title": j.title, "status": j.status, "instances": j.instances,
                      "servers": j.servers, "kind": j.kind, "machines": j.on_machines, "source": j.source, "created": j.created,
                      "finished": j.finished, "duration": j.duration, "error": j.error} for j in found],
            "busy": sorted({key for j in running for key in j.instances}),
        }

    @app.get("/api/jobs/{job_id}")
    async def job_json(job_id: str, since: int = 0):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such job")
        data = asdict(job)
        data["duration"] = job.duration
        progress = (data.get("result") or {}).get("progress")
        if isinstance(progress, dict) and progress.get("since"):
            # how long the running step has run, by this machine's clock
            progress["elapsed"] = max(0.0, time.time() - progress["since"])
        data["lines"] = job.lines[since:]
        data["next"] = len(job.lines)
        return JSONResponse(data)

    # --- server configuration -------------------------------------------

    config_lock = asyncio.Lock()

    def server_busy(name: str) -> bool:
        return any(jobs.is_busy(f"{name}/{role}") for role in ("production", "test"))

    def server_form(request: Request, title: str, original, name: str, data: dict):
        return _TEMPLATES.TemplateResponse(
            request,
            "server_form.html",
            {
                "title": title,
                "model": {
                    "original": original,
                    "name": name,
                    "server": data,
                    "active": bool(original and settings.servers[original].active),
                    "logs_dir": str(settings.logs_dir),
                    # what the form offers: the loaded plugins, with their fields
                    "types": {n: {"label": p.label, "has_process": p.has_process, "has_compose": p.has_compose,
                                  "has_restore": p.has_restore, "has_demo_database": p.has_demo_database,
                                  "fields": [_field_dict(f) for f in p.fields()]}
                              for n, p in plugins.registry().plugins.items()},
                    "default_type": plugins.DEFAULT_TYPE,
                    # where a database may come from (Copy from link)
                    "links": sorted(settings.link_targets),
                    # or a puller connection (Pullers page)
                    "connections": sorted(settings.connections),
                    # the productions a test or develop server may name (docs/environments.md)
                    "productions": sorted(n for n, s in settings.servers.items()
                                          if s.stage == "production" and s.production is not None and n != original),
                },
            },
        )

    def configured(name: str):
        srv = settings.servers.get(name)
        if srv is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No server {name}")
        return srv

    def editable(name: str):
        """A server the form edits: one whose plugin is there (one whose
        plugin is missing is left as written)."""
        srv = configured(name)
        if srv.missing_plugin:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{name} cannot be edited: {srv.error}")
        return srv

    @app.get("/config", dependencies=[Depends(admin)])
    async def config_page(request: Request):
        return _TEMPLATES.TemplateResponse(
            request,
            "config.html",
            {
                "servers": settings.servers.values(),
                "servers_file": settings.servers_file,
                "busy": {name: server_busy(name) for name in settings.servers},
            },
        )

    @app.get("/config/new", dependencies=[Depends(admin)])
    async def config_new(request: Request):
        return server_form(request, "New server", None, "", {})

    @app.get("/config/{name}/edit", dependencies=[Depends(admin)])
    async def config_edit(request: Request, name: str):
        srv = editable(name)
        return server_form(request, f"Edit {name}", name, name, server_to_dict(srv))

    @app.get("/config/{name}/clone", dependencies=[Depends(admin)])
    async def config_clone(request: Request, name: str):
        srv = editable(name)
        new_name = f"{name}_copy"
        while new_name in settings.servers:
            new_name += "_copy"
        return server_form(request, f"Clone of {name}", None, new_name, server_to_dict(srv))

    def refuse(message: str, code: int = status.HTTP_400_BAD_REQUEST):
        return JSONResponse({"error": message}, status_code=code)

    @app.post("/api/servers/save", dependencies=[Depends(admin)])
    async def config_save(payload: dict = Body(...)):
        original = payload.get("original") or None
        name = str(payload.get("name") or "").strip()
        async with config_lock:
            if original is not None and original not in settings.servers:
                return refuse(f"Server {original} no longer exists", status.HTTP_404_NOT_FOUND)
            if name != original and name in settings.servers:
                return refuse(f"A server named {name} already exists")
            if original is not None and name != original and instance_of(original) is not None:
                # the name is <workspace>-<its folder>: the folder would stay under the old one
                return refuse(f"{original} is an instance of workspace {instance_of(original)}: "
                              "its name is its folder's, it cannot be renamed")
            for busy_name in {original, name} - {None}:
                if server_busy(busy_name):
                    return refuse(f"A job is running on {busy_name}: try again when it ends")
            server_data = dict(payload.get("server") or {})
            # the status is never taken from the form: a save makes a draft,
            # only passing checks make it active
            server_data["status"] = "draft"
            kept = settings.servers.get(original) if original is not None else None
            if server_data.get("production") and server_data.get("test") and not (
                    kept is not None and kept.production is not None and kept.test is not None):
                # one environment per server; a pair of before (a workspace's) is still saved
                return refuse("A server holds a production or a test, not both: save the test as a server "
                              "of its own, stage test, its production this one")
            if kept is not None and kept.stage != "production" and not server_data.get("production"):
                # the form does not show them (yet): a saved test or develop server keeps its stage and
                # parent (a production's is what its instances say, as for a server of before)
                server_data.setdefault("stage", kept.stage)
                if kept.parent is not None:
                    server_data.setdefault("parent", kept.parent)
            try:
                parsed = parse_servers({name: server_data}, settings.logs_dir)[name]
            except (ConfigError, TypeError, ValueError, AttributeError) as exc:
                return refuse(str(exc))
            was_active = original is not None and settings.servers[original].active
            report = None
            if payload.get("activate"):
                # the server of the form gets its git credentials, as a saved one has them
                gitcredentials.apply(parsed, gitcredentials.options_for(settings, name))
                report = await checks.check_server(parsed, settings.backup_dir, settings.machine,
                                                   parent_production(parsed))
                if checks.passed(report):
                    parsed.status = "active"
                elif was_active:
                    # the live server stays as it was
                    return JSONResponse(
                        {"error": "The checks failed: nothing was saved, the server is "
                                  "still live with its previous settings",
                         "checks": [c.to_dict() for c in report]},
                        status_code=400,
                    )
            servers = {}
            for key, srv in settings.servers.items():
                # an edited server keeps its place in the list
                servers[name if key == original else key] = parsed if key == original else srv
            servers.setdefault(name, parsed)
            if original is not None and name != original:
                # a renamed production keeps its test and develop servers
                servers = {k: dataclasses.replace(v, parent=name) if v.parent == original else v
                           for k, v in servers.items()}
            error = await store(servers)
            if error:
                return error
            # a renamed server stays in its workspace; a new one is in none,
            # whatever a workspace still names
            error = await rename_in_workspaces(original, name)
            if error:
                return error
        return {
            "ok": True,
            "status": parsed.status,
            "checks": [c.to_dict() for c in report] if report is not None else None,
        }

    @app.post("/api/servers/check", dependencies=[Depends(admin)])
    async def config_check(payload: dict = Body(...)):
        """The checks on what the form holds: nothing is saved, the form stays open."""
        name = str(payload.get("name") or "").strip() or "new"
        server_data = dict(payload.get("server") or {})
        server_data["status"] = "draft"
        try:
            parsed = parse_servers({name: server_data}, settings.logs_dir)[name]
        except (ConfigError, TypeError, ValueError, AttributeError) as exc:
            return refuse(str(exc))
        gitcredentials.apply(parsed, gitcredentials.options_for(settings, name))
        report = await checks.check_server(parsed, settings.backup_dir, settings.machine,
                                                   parent_production(parsed))
        return {"ok": checks.passed(report), "checks": [c.to_dict() for c in report]}

    @app.post("/api/servers/branches", dependencies=[Depends(admin)])
    async def config_branches(payload: dict = Body(...)):
        """The branches of a repository row of the form (its path and remote)."""
        path = str(payload.get("path") or "").strip()
        remote = str(payload.get("remote") or "").strip() or "origin"
        if not path or not os.path.isabs(path):
            return refuse("Type the repository's full path first")
        if remote.startswith("-"):
            return refuse(f"Invalid remote {remote}")
        server = str(payload.get("server") or "")
        options = gitcredentials.options_for(settings, server) if SERVER_NAME.fullmatch(server) else ()
        data = await ops.remote_branches(Path(path), remote, checks.GIT_TIMEOUT, options)
        if "error" in data:
            return refuse(data["error"])
        return data

    async def write_servers(servers):
        """Write the servers file and make it current (OSError when it cannot)."""
        save_servers(settings.servers_file, servers)
        settings.servers = servers
        gitcredentials.bind(settings)
        await updater.reload()

    def parent_production(srv) -> Instance | None:
        """The production of the parent of a test or develop server, None: none."""
        parent = settings.servers.get(srv.parent) if srv.parent else None
        return parent.production if parent is not None else None

    async def store(servers):
        """write_servers; a response on error (a test or develop server whose
        production would not be there any more, or would not be one: 409)."""
        try:
            check_parents(servers)
        except ConfigError as exc:
            return refuse(str(exc), status.HTTP_409_CONFLICT)
        try:
            await write_servers(servers)
        except OSError as exc:
            return refuse(f"Cannot write {settings.servers_file}: {exc}", 500)
        return None

    async def add_draft_server(name: str, data: dict):
        """A new server, always a draft (from MCP): it goes live only with
        Test & activate on the web. ConfigError when it cannot be added."""
        async with config_lock:
            if name in settings.servers:
                raise ConfigError(f"A server named {name} already exists")
            if not isinstance(data, dict):
                raise ConfigError("the server must be a mapping of production and test")
            try:
                parsed = parse_servers({name: {**data, "status": "draft"}}, settings.logs_dir)[name]
            except (TypeError, ValueError, AttributeError) as exc:
                raise ConfigError(str(exc)) from exc
            # a parent that is no production here is refused, as on the web
            check_parents({**settings.servers, name: parsed})
            try:
                await write_servers({**settings.servers, name: parsed})
            except OSError as exc:
                raise ConfigError(f"Cannot write {settings.servers_file}: {exc}") from exc
            return parsed

    # --- new Odoo servers made here (odoo/odooservers.py, docs/odoo_servers.md) ---

    @app.get("/config/new-odoo", dependencies=[Depends(admin)])
    async def config_new_odoo(request: Request):
        """The wizard: an Odoo server made, configured and live in one job."""
        found = await asyncio.to_thread(odooservers.pythons)
        versions = [{"version": v, "python": str(odooservers.python_for(v, found) or "")} for v in odooservers.PYTHONS]
        return _TEMPLATES.TemplateResponse(request, "new_odoo.html", {
            "problem": await odooservers.allowed(),
            "missing": await asyncio.to_thread(odooservers.missing_packages),
            "versions": versions,
            "base": str(odoohelper.BASE),
            "servers": sorted(settings.servers),
        })

    @app.post("/api/servers/create-odoo", dependencies=[Depends(admin)])
    async def create_odoo(payload: dict = Body(...), me: Principal = Depends(current_user)):
        try:
            spec = odooservers.parse_spec(payload, set(settings.servers))
        except JobFailed as exc:
            return refuse(str(exc))
        python = await asyncio.to_thread(odooservers.python_for, spec.version)
        if python is None:
            low, high = odooservers.PYTHONS[spec.version]
            return refuse(f"no Python {low[0]}.{low[1]} to {high[0]}.{high[1]} on this machine for Odoo {spec.version}")
        spec.python = str(python)
        problem = await odooservers.allowed()
        if problem:
            return refuse(problem)
        if any(jobs.is_busy(f"{spec.server_of(role)}/{role}") for role in spec.roles):
            return refuse(f"A job is running on {spec.name}")
        # the git credentials: those of another server, and/or one typed here
        scope = f"server:{spec.name}"
        source = str(payload.get("credentials_from") or "").strip()
        cred = payload.get("credential") or {}
        async with credentials_lock:
            try:
                found = await asyncio.to_thread(gitcredentials.load, settings.credentials_file)
                entries = dict(found.get(f"server:{source}", {})) if source in settings.servers else {}
                if cred.get("host") or cred.get("token"):
                    one = gitcredentials.check(str(cred.get("host") or ""), str(cred.get("username") or "").strip(),
                                               str(cred.get("token") or ""))
                    entries[one.host] = one
                if entries:
                    found[scope] = entries
                    await asyncio.to_thread(gitcredentials.save, settings.credentials_file, found)
            except gitcredentials.CredentialError as exc:
                return refuse(str(exc))
            except OSError as exc:
                return refuse(f"Cannot write {settings.credentials_file}: {exc}", 500)
        git_options = gitcredentials.options_for(settings, spec.name)

        async def save(data: dict):
            """{name: data} of the production and its test server, saved together."""
            async with config_lock:
                added = [n for n in data if n in settings.servers]
                if added:
                    raise JobFailed(f"a server {', '.join(added)} was added meanwhile")
                try:
                    parsed = parse_servers(data, settings.logs_dir)
                except ConfigError as exc:
                    raise JobFailed(str(exc)) from None
                error = await store({**settings.servers, **parsed})
            if error is not None:
                raise JobFailed(f"the servers file was not written: {error.body.decode()}")
            return {n: settings.servers[n] for n in data}

        async def action(job):
            try:
                await odooservers.create(job, spec, git_options, save)
            except BaseException:
                if spec.name not in settings.servers:
                    async with credentials_lock:
                        found = await asyncio.to_thread(gitcredentials.load, settings.credentials_file)
                        if found.pop(scope, None) is not None:
                            await asyncio.to_thread(gitcredentials.save, settings.credentials_file, found)
                raise

        job = jobs.submit(f"New Odoo server {spec.name} (Odoo {spec.version})",
                          [f"{spec.server_of(role)}/{role}" for role in spec.roles], f"manual: {me}", action)
        return {"job": job.id}

    def made_here(name: str):
        """(server) of a request on a server made here; a response when refused."""
        server = settings.servers.get(name)
        if server is None or not server.active:
            return refuse(f"No server {name}", status.HTTP_404_NOT_FOUND)
        if not odooservers.managed(server):
            return refuse(f"{name} was not made by OmniaCLI: change its repositories in its configuration")
        if server_busy(name):
            return refuse(f"A job is running on {name}: try again when it ends")
        return server

    def all_databases() -> set[str]:
        """The databases the servers here name."""
        return {str(db) for srv in settings.servers.values() for i in srv.instances.values()
                if (db := getattr(i.options, "database", None))}

    def child_form(srv) -> dict | None:
        """What New test / New develop on a production made here shows; None: not offered."""
        if srv.stage != "production" or srv.production is None or not odooservers.managed(srv):
            return None
        taken = set(settings.servers)
        return {"url": f"/api/servers/{srv.name}/children/create",
                "names": {stage: odooservers.default_child_name(srv.name, stage, taken)
                          for stage in odooservers.CHILD_STAGES},
                "repositories": [{"name": r.name, "branch": r.branch} for r in srv.production.repositories],
                "copy_problem": odooservers.can_copy(srv.production)}

    @app.post("/api/servers/{name}/children/create", dependencies=[Depends(admin)])
    async def server_child_create(name: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """New test / New develop: a server of its own made of production name
        (docs/environments.md), live at the end."""
        parent = made_here(name)
        if isinstance(parent, JSONResponse):
            return parent
        if parent.stage != "production" or parent.production is None:
            return refuse(f"{name} is not a production: a test or develop server is made of a production")
        try:
            spec = odooservers.parse_child(parent, payload, set(settings.servers), all_databases())
        except JobFailed as exc:
            return refuse(str(exc))
        spec.python = odooservers.python_of(parent.production) or ""
        if not spec.python:
            version = odooservers.odoo_major(parent.production)
            found = await asyncio.to_thread(odooservers.python_for, f"{version}.0") if version else None
            if found is None:
                return refuse(f"the Python of {name}'s venv is not known, and none found for Odoo {version}")
            spec.python = str(found)
        problem = await odooservers.allowed()
        if problem:
            return refuse(problem)
        production = parent.production

        def parse(data: dict):
            return parse_servers({spec.name: data}, settings.logs_dir)[spec.name]

        async def save(data: dict):
            async with config_lock:
                added = [n for n in data if n in settings.servers]
                if added:
                    raise JobFailed(f"a server {', '.join(added)} was added meanwhile")
                try:
                    parsed = parse_servers(data, settings.logs_dir)
                except ConfigError as exc:
                    raise JobFailed(str(exc)) from None
                error = await store({**settings.servers, **parsed})
            if error is not None:
                raise JobFailed(f"the servers file was not written: {error.body.decode()}")
            return {n: settings.servers[n] for n in data}

        async def action(job):
            await odooservers.make_child(job, spec, production, gitcredentials.options_for(settings, name),
                                         settings.backup_dir, parse, save)

        job = jobs.submit(f"New {spec.stage} server {spec.name} of {name}", [production.key, f"{spec.name}/test"],
                          f"manual: {me}", action)
        return {"job": job.id}

    @app.post("/api/servers/{name}/repositories/add", dependencies=[Depends(admin)])
    async def server_repository_add(name: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """A repository cloned into the production and test of a server made
        here, named in their odoo.conf, both restarted."""
        server = made_here(name)
        if isinstance(server, JSONResponse):
            return server
        repo, url = str(payload.get("name") or "").strip(), str(payload.get("url") or "").strip()
        roles = [r for r in ROLES if server.instances.get(r)]
        branches = {role: str(payload.get(f"{role}_branch") or "").strip() or str(payload.get("production_branch") or "").strip()
                    for role in roles}
        try:
            for branch in branches.values():
                odooservers.check_repository(repo, url, branch)
        except JobFailed as exc:
            return refuse(str(exc))
        if any(inst.repository(repo) for inst in server.instances.values()):
            return refuse(f"{name} has a repository {repo} already")

        async def action(job):
            await odooservers.add_repository(job, server, repo, url, branches, gitcredentials.options_for(settings, name),
                                           set_repositories)

        job = jobs.submit(f"Add repository {repo} to {name}", [f"{name}/{role}" for role in roles],
                          f"manual: {me}", action)
        return {"job": job.id}

    @app.post("/api/servers/{name}/repositories/remove", dependencies=[Depends(admin)])
    async def server_repository_remove(name: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        server = made_here(name)
        if isinstance(server, JSONResponse):
            return server
        repo = str(payload.get("name") or "")
        if not any(inst.repository(repo) for inst in server.instances.values()):
            return refuse(f"{name} has no repository {repo}", status.HTTP_404_NOT_FOUND)
        if repo == "odoo":
            return refuse("Odoo's own repository stays")

        async def action(job):
            await odooservers.remove_repository(job, server, repo, set_repositories)

        job = jobs.submit(f"Remove repository {repo} from {name}", [f"{name}/{role}" for role in server.instances],
                          f"manual: {me}", action)
        return {"job": job.id}

    @app.get("/config/discover", dependencies=[Depends(admin)])
    async def config_discover(request: Request):
        return _TEMPLATES.TemplateResponse(request, "discover.html", {
            "stages": STAGES,
            # what a test or develop server found may name as its production
            "productions": sorted(n for n, s in settings.servers.items()
                                  if s.stage == "production" and s.production is not None)})

    @app.get("/api/servers/discover", dependencies=[Depends(admin)])
    async def discover_list():
        """What every plugin finds on this machine (Discover page)."""
        known = [i for s in settings.servers.values() for i in s.instances.values()]
        found = []
        for name, plugin in plugins.registry().plugins.items():
            try:
                items = await plugin.discover([i for i in known if i.type == name])
            except Exception as exc:  # noqa: BLE001 - one plugin does not hide the others
                _logger.exception("discover of %s", name)
                found.append({"type": name, "type_label": plugin.label, "error": str(exc)})
                continue
            found.extend({"type": name, "type_label": plugin.label, **item.to_dict()} for item in items)
        return {"found": found, "names": sorted(settings.servers)}

    @app.post("/api/servers/discover", dependencies=[Depends(admin)])
    async def discover_save(payload: dict = Body(...)):
        """Save what the Discover page chose as drafts: items of {name, stage,
        parent, type, instance}, each one server of one environment
        (docs/environments.md); parent: a production here or of these items.
        An item of before gives role instead of stage (production or test)."""
        servers: dict[str, dict] = {}
        for item in payload.get("items") or []:
            if not isinstance(item, dict) or not isinstance(item.get("instance"), dict):
                return refuse("Every item needs a name, a stage, a type and its instance")
            name = str(item.get("name") or "").strip()
            stage = str(item.get("stage") or item.get("role") or "")
            parent = str(item.get("parent") or "").strip()
            kind = str(item.get("type") or "")
            if not SERVER_NAME.fullmatch(name):
                return refuse(f"{name!r}: a server name is letters, digits, '.', '_' and '-'")
            if stage not in STAGES:
                return refuse(f"{name}: the stage is {', '.join(STAGES)}")
            if name in servers:
                return refuse(f"{name}: two instances with this name; each server holds one environment: "
                              "give the test its own name and its production")
            server = servers[name] = {"type": kind, "status": "draft"}
            if stage == "production":
                server["production"] = item["instance"]
            else:
                server.update({"stage": stage, "test": item["instance"]})
                if parent:
                    server["parent"] = parent
        if not servers:
            return refuse("Choose at least one instance")
        async with config_lock:
            taken = [n for n in servers if n in settings.servers]
            if taken:
                return refuse(f"A server named {', '.join(taken)} already exists")
            try:
                parsed = parse_servers(servers, settings.logs_dir)
            except (ConfigError, TypeError, ValueError, AttributeError) as exc:
                return refuse(str(exc))
            error = await store({**settings.servers, **parsed})
            if error:
                return error
        return {"ok": True, "created": [{"name": n, "error": s.error} for n, s in parsed.items()]}

    @app.post("/api/servers/{name}/test", dependencies=[Depends(admin)])
    async def config_test(name: str):
        """Run the checks; a draft that passes them becomes active."""
        async with config_lock:
            srv = settings.servers.get(name)
            if srv is None:
                return refuse(f"No server {name}", status.HTTP_404_NOT_FOUND)
            report = await checks.check_server(srv, settings.backup_dir, settings.machine,
                                               parent_production(srv))
            ok = checks.passed(report)
            if ok and not srv.active:
                srv.status = "active"
                error = await store(dict(settings.servers))
                if error:
                    srv.status = "draft"
                    return error
        return {"ok": ok, "status": srv.status, "checks": [c.to_dict() for c in report]}

    @app.post("/api/servers/{name}/deactivate", dependencies=[Depends(admin)])
    async def config_deactivate(name: str):
        async with config_lock:
            srv = settings.servers.get(name)
            if srv is None:
                return refuse(f"No server {name}", status.HTTP_404_NOT_FOUND)
            if server_busy(name):
                return refuse(f"A job is running on {name}: try again when it ends")
            srv.status = "draft"
            error = await store(dict(settings.servers))
            if error:
                srv.status = "active"
                return error
        return {"ok": True, "status": "draft"}

    @app.post("/api/servers/delete", dependencies=[Depends(admin)])
    async def config_delete(payload: dict = Body(...)):
        name = str(payload.get("name") or "")
        async with config_lock:
            if name not in settings.servers:
                return refuse(f"No server {name}", status.HTTP_404_NOT_FOUND)
            if server_busy(name):
                return refuse(f"A job is running on {name}: try again when it ends")
            workspace = instance_of(name)
            if workspace is not None:
                # its containers and folder would stay, unseen, and keep its name in the certificate
                return refuse(f"{name} is an instance of workspace {workspace}: remove it on the workspace's page, "
                              "which removes its containers and files too", status.HTTP_409_CONFLICT)
            error = await forget_server(name)
            if error:
                return error
        return {"ok": True}

    def instance_of(name: str) -> str | None:
        """The workspace whose instance the server name is (<workspace>-<instance>,
        a folder on its disk), None: none. A workspace's other servers are not."""
        workspace = settings.workspace_of(name)
        return workspace if workspace is not None and name in settings.workspaces[workspace].servers \
            and name.startswith(f"{workspace}-") else None

    async def forget_server(name: str):
        """name out of the servers file and of its workspaces (under
        config_lock); a response when refused."""
        children = [c.name for c in settings.children(name)]
        if children:
            return refuse(f"{name} is the production of {', '.join(children)}: delete them first",
                          status.HTTP_409_CONFLICT)
        servers = {k: v for k, v in settings.servers.items() if k != name}
        error = await store(servers)
        if error:
            return error
        # out of its workspace: a later server of the same name is not in it
        return await rename_in_workspaces(name, None)

    @app.post("/api/servers/{name}/remove", dependencies=[Depends(admin)])
    async def server_remove(name: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """Delete server: a test or develop server made here taken away with
        its unit, folder, sudoers lines and database (docs/environments.md)."""
        srv = made_here(name)
        if isinstance(srv, JSONResponse):
            return srv
        problem = odooservers.can_delete(srv)
        if problem:
            return refuse(problem)
        if str(payload.get("confirm") or "") != name:
            return refuse(f"type the name {name} to confirm")
        problem = await odooservers.allowed()
        if problem:
            return refuse(problem)
        database = str(srv.test.options.database)
        shared = any(getattr(i.options, "database", None) == database
                     for other in settings.servers.values() if other.name != name for i in other.instances.values())
        backup = bool(payload.get("backup"))

        async def forget():
            async with config_lock:
                error = await forget_server(name)
            if error is not None:
                raise JobFailed(f"{name} stays in the servers file: {error.body.decode()}")

        async def action(job):
            await odooservers.delete_child(job, srv, settings.backup_dir, backup, shared, forget)

        job = jobs.submit(f"Delete {srv.stage} server {name}", [srv.test.key], f"manual: {me}", action)
        return {"job": job.id}

    # --- workspaces -------------------------------------------------------

    workspaces_lock = asyncio.Lock()

    async def store_workspaces(found: dict[str, Workspace]):
        """Write the workspaces file and make it current; a response on error."""
        try:
            await asyncio.to_thread(save_workspaces, settings.workspaces_file, found)
        except OSError as exc:
            return refuse(f"Cannot write {settings.workspaces_file}: {exc}", 500)
        settings.workspaces = found
        gitcredentials.bind(settings)
        return None

    async def rename_in_workspaces(old: str | None, new: str | None):
        """The server old is now new (None: deleted); a new server (old None)
        leaves any workspace that still names it."""
        if old == new:
            return None
        async with workspaces_lock:
            changed = {}
            for ws in settings.workspaces.values():
                # a workspace naming new still (a deleted server's leftover) loses it
                names = [s for s in ws.servers if new is None or s != new]
                if old is not None:
                    names = [n for n in (new if s == old else s for s in names) if n is not None]
                changed[ws.name] = names_follow(ws, dataclasses.replace(ws, servers=names), old, new)
            if changed == settings.workspaces:
                return None
            return await store_workspaces(changed)

    def names_follow(before: Workspace, ws: Workspace, old: str | None, new: str | None) -> Workspace:
        """The main instance and the subdomains of ws after the server old
        became new (None: deleted): renamed with it, or dropped."""
        prefix = f"{ws.name}-"
        gone = old[len(prefix):] if old and old in before.servers and old.startswith(prefix) else None
        now = new[len(prefix):] if new and new in ws.servers and new.startswith(prefix) else None
        main = (now or "") if gone and ws.main == gone else ws.main
        subdomains = {sub: (now if gone and target == gone else target) for sub, target in ws.subdomains.items()}
        instances = ws.instances()
        return dataclasses.replace(
            ws, main=main if main in instances else "",
            subdomains={s: t for s, t in subdomains.items() if t in instances and s not in instances})

    def submit_publish(ws: Workspace, source: str):
        """A job: the workspace's nginx site and certificate, as it is when the job runs."""
        async def action(job):
            current = settings.workspaces.get(ws.name)
            if current is None:
                raise JobFailed(f"no workspace {ws.name}")
            job.result = await workspaceops.publish(job, current)
        return jobs.submit(f"Names of workspace {ws.name}", [f"{s}/{r}" for s in ws.servers for r in ROLES],
                           source, action)

    async def mark_published() -> None:
        """Every instance a workspace's nginx site serves with https opens at
        that name, not at localhost (Instance.web_url): read from the site
        as it is now, so a certificate not there yet keeps localhost."""
        urls = await asyncio.to_thread(workspaceops.published_urls, settings.workspaces, settings.servers)
        for srv in settings.servers.values():
            for inst in srv.instances.values():
                inst.published = urls.get(inst.key)

    def site_names(ws: Workspace) -> list[dict]:
        try:
            return web_names(ws.domain, {i: instance_roles(settings.servers[workspaceops.server_name(ws, i)])
                                         for i in ws.instances() if workspaceops.server_name(ws, i) in settings.servers},
                             ws.main, ws.subdomains) if ws.domain else []
        except ConfigError:
            return []

    def instance_roles(server) -> tuple[str, ...]:
        """The roles a workspace's instance has: production and test, or test
        only (a demo instance)."""
        return tuple(role for role in ROLES if getattr(server, role, None) is not None)

    def workspace_rows() -> list[dict]:
        return [{**ws.to_dict(), "name": ws.name, "storage_problem": settings.storage_problem(ws),
                 "instances_count": len([s for s in ws.servers if s in settings.servers])}
                for ws in sorted(settings.workspaces.values(), key=lambda w: w.name)]

    # --- git credentials (gitcredentials.py) ---------------------------------

    credentials_lock = asyncio.Lock()

    def workspace_credentials(name: str) -> list[dict]:
        try:
            return credential_rows(gitcredentials.load(settings.credentials_file), f"workspace:{name}")
        except gitcredentials.CredentialError:
            return []

    def credential_rows(found, scope: str) -> list[dict]:
        return [c.public() for c in sorted(found.get(scope, {}).values(), key=lambda c: c.host)]

    async def change_credentials(scope: str, payload: dict, delete: bool):
        """Add or change (a token left empty keeps the one saved) or delete
        one host's credential of a scope; then every repository gets them."""
        host = str(payload.get("host") or "").strip().lower()
        async with credentials_lock:
            try:
                found = await asyncio.to_thread(gitcredentials.load, settings.credentials_file)
                entries = dict(found.get(scope, {}))
                if delete:
                    if entries.pop(host, None) is None:
                        return refuse(f"No credential for {host}", status.HTTP_404_NOT_FOUND)
                else:
                    token = str(payload.get("token") or "")
                    if not token and host in entries:
                        token = entries[host].token
                    cred = gitcredentials.check(host, str(payload.get("username") or "").strip(), token)
                    entries[cred.host] = cred
                found[scope] = entries
                await asyncio.to_thread(gitcredentials.save, settings.credentials_file, found)
            except gitcredentials.CredentialError as exc:
                return refuse(str(exc))
            except OSError as exc:
                return refuse(f"Cannot write {settings.credentials_file}: {exc}", 500)
            await asyncio.to_thread(gitcredentials.bind, settings)
        return {"ok": True, "credentials": credential_rows(found, scope)}

    @app.get("/credentials", dependencies=[Depends(admin)])
    async def credentials_page(request: Request):
        """The git credentials of every server and workspace (users of the machine only)."""
        try:
            found = await asyncio.to_thread(gitcredentials.load, settings.credentials_file)
            error = None
        except gitcredentials.CredentialError as exc:
            found, error = {}, str(exc)
        scopes = ([{"kind": "server", "name": n, "workspace": settings.workspace_of(n),
                    "credentials": credential_rows(found, f"server:{n}")} for n in sorted(settings.servers)]
                  + [{"kind": "workspace", "name": n, "workspace": None,
                      "credentials": credential_rows(found, f"workspace:{n}")} for n in sorted(settings.workspaces)]
                  + [{"kind": "builds", "name": gitcredentials.BUILDS_SCOPE.split(":", 1)[1], "workspace": None,
                      "credentials": credential_rows(found, gitcredentials.BUILDS_SCOPE)}])
        return _TEMPLATES.TemplateResponse(
            request, "credentials.html",
            {"scopes": scopes, "error": error, "credentials_file": settings.credentials_file})

    @app.post("/api/credentials/save", dependencies=[Depends(admin)])
    async def credentials_save(payload: dict = Body(...)):
        try:
            scope = gitcredentials.scope_of(str(payload.get("kind") or ""), str(payload.get("name") or ""))
        except gitcredentials.CredentialError as exc:
            return refuse(str(exc))
        name = scope.split(":", 1)[1]
        if scope != gitcredentials.BUILDS_SCOPE and \
                name not in (settings.servers if scope.startswith("server:") else settings.workspaces):
            return refuse(f"No {scope.split(':', 1)[0]} {name}", status.HTTP_404_NOT_FOUND)
        return await change_credentials(scope, payload, delete=False)

    @app.post("/api/credentials/delete", dependencies=[Depends(admin)])
    async def credentials_delete(payload: dict = Body(...)):
        try:
            scope = gitcredentials.scope_of(str(payload.get("kind") or ""), str(payload.get("name") or ""))
        except gitcredentials.CredentialError as exc:
            return refuse(str(exc))
        return await change_credentials(scope, payload, delete=True)

    @app.post("/api/workspaces/{workspace}/credentials/save", dependencies=[Depends(admin)])
    async def workspace_credentials_save(workspace: str, payload: dict = Body(...)):
        """The workspace's git credentials, set by its admins."""
        ws = a_workspace(workspace)
        return await change_credentials(gitcredentials.scope_of("workspace", ws.name), payload, delete=False)

    @app.post("/api/workspaces/{workspace}/credentials/delete", dependencies=[Depends(admin)])
    async def workspace_credentials_delete(workspace: str, payload: dict = Body(...)):
        ws = a_workspace(workspace)
        return await change_credentials(gitcredentials.scope_of("workspace", ws.name), payload, delete=True)

    @app.get("/workspaces", dependencies=[Depends(admin)])
    async def workspaces_page(request: Request):
        """The customers' workspaces (users of the machine only)."""
        return _TEMPLATES.TemplateResponse(
            request, "workspaces.html",
            {"workspaces": workspace_rows(), "workspaces_file": settings.workspaces_file,
             "servers": sorted(settings.servers), "users": sorted(settings.users),
             "user_roles": {n: settings.user_role(n) for n in settings.users},
             "storage_roots": settings.storage_roots, "storage_error": settings.storage_error,
             "system_config": pluginstore.SYSTEM_CONFIG,
             "roles": ACCESS_ROLES, "limits": WORKSPACE_LIMITS,
             "templates": await asyncio.to_thread(template_rows),
             "templates_index": templatestore.index_url(settings.plugin_source)},
        )

    def template_rows() -> list[dict]:
        """The templates here: the package's and those downloaded, and which one is used."""
        package = stacktemplates.available([workspacehelper.TEMPLATES])
        downloaded = stacktemplates.available([templatestore.INSTALLED])
        used = workspaceops.templates()
        return [{"name": name, "label": used[name].label, "package": package[name].version if name in package else None,
                 "downloaded": downloaded[name].version if name in downloaded else None,
                 "used": used[name].version} for name in sorted(used)]

    @app.get("/api/templates/available", dependencies=[Depends(admin)])
    async def templates_available():
        """The templates published for download (signed), with the version used here."""
        try:
            found = await templatestore.available(settings.plugin_source)
        except pluginstore.StoreError as exc:
            return refuse(str(exc), status.HTTP_502_BAD_GATEWAY)
        used = await asyncio.to_thread(workspaceops.templates)
        return {"index": templatestore.index_url(settings.plugin_source),
                "templates": [{**t, "used": used[t["name"]].version if t["name"] in used else None} for t in found]}

    @app.post("/api/templates/{name}/install")
    async def template_install(name: str, user: Principal = Depends(admin)):
        """Download a published template, check it, and install it through
        the root helper: new instances are made from it (the higher version)."""
        try:
            found = {t["name"]: t for t in await templatestore.available(settings.plugin_source)}
        except pluginstore.StoreError as exc:
            return refuse(str(exc), status.HTTP_502_BAD_GATEWAY)
        template = found.get(name)
        if template is None:
            return refuse(f"The index publishes no template {name}", status.HTTP_404_NOT_FOUND)
        if template.get("error"):
            return refuse(f"{name}: {template['error']}")

        async def action(job):
            manifest = await templatestore.download(job, settings.plugin_source, template,
                                                    templatestore.templates_dir(settings.jobs_dir))
            await ops.run(job, workspaceops.helper("template-install", name), timeout=workspaceops.HELPER_TIMEOUT)
            job.result = {"template": name, "version": manifest["version"]}
            job.log(f"Template {name} {manifest['version']} installed: new instances are made from it")

        job = jobs.submit(f"Install template {name} {template.get('version', '')}".strip(), ["omniacli/templates"],
                          f"manual: {user}", action)
        return {"job": job.id}

    @app.get("/api/workspaces/load", dependencies=[Depends(admin)])
    async def workspaces_load(since: int = 0):
        """The machine's load and each workspace's now (metrics.py): CPU in
        percent of one core, memory in MiB, traffic in bytes per second;
        series, each workspace's points after since (the list's sparks)."""
        machine = sampler.machine_series()
        return {"cores": sampler.cores, "interval": 5, "machine": machine[-1] if machine else None,
                "workspaces": sampler.workspace_now(),
                "series": {name: sampler.workspace_series(name, since) for name in settings.workspaces} if since else {}}

    @app.get("/api/workspaces/{workspace}/load")
    async def workspace_load(workspace: str, since: int = 0):
        """One workspace's load for its members (the Dashboard): its points
        after since (metrics.py), its limits, and its disk, used and size, in
        bytes. Not the machine's load, nor the room of its real disk."""
        ws = settings.workspaces.get(workspace)
        if ws is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No workspace {workspace}")
        disk, disk_error = None, ""
        if settings.storage_problem(ws):
            disk_error = "its storage is not usable: ask an admin"
        elif ws.storage:
            try:
                found = await workspaceops.space()
            except workspaceops.SpaceError:
                disk_error = "the disk cannot be read now"
            else:
                r = workspaceops.room(found, settings.workspaces, ws.storage, ws.name)
                if r is not None:
                    disk = {"used": r["own_used"], "size": r["own_size"],
                            "forecast": disk_history.workspace_forecast(ws.name)}
        return {"interval": 5, "points": sampler.workspace_series(ws.name, since),
                "limits": {k: ws.limits.get(k) for k in ("cpus", "memory_gb", "disk_gb")},
                "disk": disk, "disk_error": disk_error}

    @app.get("/api/workspaces/space", dependencies=[Depends(admin)])
    async def workspaces_space():
        """The room of each storage root's real disk, for each workspace and
        for a new one (""): what its disk may have (README, Workspaces)."""
        try:
            found = await workspaceops.space()
        except workspaceops.SpaceError as exc:
            hint = f". {workspaceops.HELPERS_HINT}" if workspaceops.helpers_refused(str(exc)) else ""
            return refuse(f"The room of the disks cannot be read: {exc}{hint}", status.HTTP_502_BAD_GATEWAY)
        return {"roots": {root: {name or "": workspaceops.room(found, settings.workspaces, root, name)
                                 for name in (None, *settings.workspaces)}
                          for root in settings.storage_roots},
                "forecasts": {name: disk_history.workspace_forecast(name) for name in settings.workspaces},
                # the machine's disk under each storage, and its estimate (Disks page)
                "real_disks": await storage_disks()}

    async def storage_disks() -> dict[str, dict]:
        points = [m[1] for m in await asyncio.to_thread(disks.mounts)]
        found = {}
        for root, folder in settings.storage_roots.items():
            mount = disks.holder(folder, points)
            if mount:
                found[root] = {"mount": mount, "forecast": disk_history.forecast_of(mount)}
        return found

    @app.post("/api/workspaces/save", dependencies=[Depends(admin)])
    async def workspace_save(payload: dict = Body(...), me: Principal = Depends(current_user)):
        """Create (new: true) or change a workspace: its servers and members
        must exist, a server and a domain are in one workspace only."""
        name = str(payload.get("name") or "").strip()
        new = bool(payload.get("new"))
        async with workspaces_lock:
            if new and name in settings.workspaces:
                return refuse(f"A workspace named {name} already exists")
            if not new and name not in settings.workspaces:
                return refuse(f"No workspace {name}", status.HTTP_404_NOT_FOUND)
            data = {key: payload.get(key) for key in ("label", "domain", "storage", "limits", "servers", "members",
                                                       "parameter_bounds")}
            before = settings.workspaces.get(name)
            if before is not None:
                # the names are the workspace's admins' (its page)
                data.update(main=before.main, subdomains=before.subdomains, certificate=before.certificate)
            try:
                found = parse_workspaces({**{n: ws.to_dict() for n, ws in settings.workspaces.items()}, name: data},
                                         settings.storage_roots)
            except ConfigError as exc:
                return refuse(str(exc))
            ws = found[name]
            if ws.storage and ws.storage not in settings.storage_roots:
                return refuse(f"storage: {ws.storage} is not one of workspaces.storage of the main configuration "
                              f"({', '.join(settings.storage_roots) or 'none'}): pick one of them")
            unknown = [s for s in ws.servers if s not in settings.servers]
            if unknown:
                return refuse(f"No server {', '.join(unknown)}")
            strangers = [u for u in ws.members if u not in settings.users]
            if strangers:
                return refuse(f"No user {', '.join(strangers)}")
            if ws.storage and ws.limits.get("disk_gb") and (
                    before is None or before.storage != ws.storage
                    or before.limits.get("disk_gb") != ws.limits.get("disk_gb")):
                try:
                    room = await workspaceops.space()
                except workspaceops.SpaceError:
                    room = None
                problem = workspaceops.disk_problem(room, found, ws, bool(payload.get("force_disk")))
                if problem:
                    return refuse(f"disk_gb: {problem}")
            refused = await store_workspaces(found)
            if refused:
                return refused
        if before is None or not ws.instances():
            return {"ok": True}
        names = before.domain != ws.domain
        resources = any(before.limits.get(k) != ws.limits.get(k) for k in ("cpus", "memory_gb"))
        if not (names or resources):
            return {"ok": True}

        async def action(job):
            current = settings.workspaces.get(ws.name)
            if current is None:
                raise JobFailed(f"no workspace {ws.name}")
            if resources:
                await workspaceops.apply_limits(job, current)
            if names:
                job.result = await workspaceops.publish(job, current)
        job = jobs.submit(f"Workspace {ws.name}: " + ", ".join(
            [w for w, on in (("CPU and memory", resources), ("names", names)) if on]),
            [f"{s}/{r}" for s in ws.servers for r in ROLES], f"manual: {me}", action)
        return {"ok": True, "job": job.id}

    @app.post("/api/workspaces/delete", dependencies=[Depends(admin)])
    async def workspace_delete(payload: dict = Body(...)):
        """Delete a workspace: its servers stay, its users of workspaces only
        no longer see them."""
        name = str(payload.get("name") or "")
        async with workspaces_lock:
            if name not in settings.workspaces:
                return refuse(f"No workspace {name}", status.HTTP_404_NOT_FOUND)
            return await store_workspaces({n: ws for n, ws in settings.workspaces.items() if n != name}) \
                or {"ok": True}

    def a_workspace(name: str) -> Workspace:
        found = settings.workspaces.get(name)
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No workspace {name}")
        return found

    @app.get("/workspaces/{workspace}", dependencies=[Depends(admin)])
    async def workspace_page(request: Request, workspace: str):
        """The users and the instances of a workspace, for its admins (and the machine's)."""
        ws = a_workspace(workspace)
        me = request.state.user
        members = [{"name": n, "role": r, "only_here": only_here(n, ws.name)} for n, r in sorted(ws.members.items())]
        found = await asyncio.to_thread(workspaceops.templates)
        return _TEMPLATES.TemplateResponse(
            request, "workspace.html",
            {"ws": ws, "members": members, "roles": ACCESS_ROLES, "me": me.name, "min_password": _MIN_PASSWORD,
             "servers": [n for n in ws.servers if n in settings.servers],
             "templates": [t.to_dict() for t in found.values()],
             "has_demo": bool(getattr(plugins.registry().get(workspaceops.SERVER_TYPE), "has_demo_database", False)),
             "can_create": bool(ws.storage and ws.limits.get("disk_gb")) and settings.storage_problem(ws) is None,
             "storage_problem": settings.storage_problem(ws),
             "instances": [i for i in ws.instances() if workspaceops.server_name(ws, i) in settings.servers],
             "left": await asyncio.to_thread(workspaceops.left_on_disk, ws, settings.servers),
             "parameters": {n: {role: role_parameters(ws, n[len(ws.name) + 1:], role)
                                for role in instance_roles(settings.servers[n])}
                            for n in ws.servers if n in settings.servers and n.startswith(f"{ws.name}-")},
             "demo": {n: settings.servers[n].demo.to_dict() for n in ws.servers
                      if n in settings.servers and settings.servers[n].demo is not None},
             "repositories": {n: {role: [{"name": r.name, "branch": r.branch} for r in getattr(settings.servers[n], role).repositories]
                                  for role in ROLES if getattr(settings.servers[n], role) is not None}
                              for n in ws.servers if n in settings.servers},
             "sites": site_names(ws), "certificates": CERTIFICATES,
             "credentials": await asyncio.to_thread(workspace_credentials, ws.name),
             "instances_left": None if not ws.limits.get("instances")
             else int(ws.limits["instances"]) - len([n for n in ws.servers if n in settings.servers])},
        )

    @app.post("/api/workspaces/{workspace}/instances/create", dependencies=[Depends(admin)])
    async def instance_create(workspace: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """A new instance of the workspace, production and test, from a
        template: a job (the disk, the projects, the databases); then the
        server, of type docker, is the workspace's. With demo settings
        ({cron, modules, demo_data, language}) a demo instance: its test
        only, a server of stage demo whose database the demo job makes now
        and again at the cron's times (docs/environments.md)."""
        ws = a_workspace(workspace)
        instance = str(payload.get("instance") or "").strip()
        if not WORKSPACE_NAME.fullmatch(instance):
            return refuse("An instance's name is 1-32 lower case letters, digits and -")
        if instance == TEST_LABEL or instance in ws.subdomains:
            return refuse(f"{instance} is {'the name of the test sites' if instance == TEST_LABEL else 'a subdomain'} "
                          "of the workspace: an instance needs another name")
        name = workspaceops.server_name(ws, instance)
        template = (await asyncio.to_thread(workspaceops.templates)).get(str(payload.get("template") or ""))
        if template is None:
            return refuse(f"No template {payload.get('template')!r}")
        try:
            values = template.values({str(k): str(v) for k, v in (payload.get("values") or {}).items()})
        except stacktemplates.TemplateError as exc:
            return refuse(str(exc))
        demo = None
        if payload.get("demo") is not None:
            plugin = plugins.registry().get(workspaceops.SERVER_TYPE)
            if plugin is None:
                return refuse(f"No plugin of type {workspaceops.SERVER_TYPE}: no demo instance")
            try:
                demo = parse_demo(name, payload.get("demo"), plugin)
            except ConfigError as exc:
                return refuse(str(exc))
        roles = ("test",) if demo else ROLES
        if not ws.storage or not ws.limits.get("disk_gb"):
            return refuse(f"Workspace {ws.name} has no storage or no disk limit: the machine's admins set them")
        if settings.storage_problem(ws):
            return refuse(f"Workspace {ws.name} cannot be used: {settings.storage_problem(ws)}")
        async with workspaces_lock:
            ws = a_workspace(workspace)
            if name in settings.servers or name in ws.servers:
                return refuse(f"A server named {name} exists already")
            mine = [n for n in ws.servers if n in settings.servers]
            if ws.limits.get("instances") and len(mine) >= ws.limits["instances"]:
                return refuse(f"Workspace {ws.name} has its {int(ws.limits['instances'])} instances already")
            # the server is the workspace's from now: its job is seen there
            refused = await store_workspaces({**settings.workspaces,
                                              ws.name: dataclasses.replace(ws, servers=[*ws.servers, name])})
            if refused:
                return refused

        async def action(job):
            try:
                data = await workspaceops.create_instance(job, ws, instance, template, values, demo,
                                                          settings.logs_dir)
                parsed = parse_servers({name: {**data, "status": "active"}}, settings.logs_dir)[name]
                async with config_lock:
                    error = await store({**settings.servers, name: parsed})
                if error is not None:
                    raise JobFailed(f"the instance runs, but the servers file was not written: {error.body.decode()}")
            except BaseException:
                await rename_in_workspaces(name, None)
                raise
            job.result = {"server": name}
            job.log(f"Server {name}" + (" (demo)" if demo else "") + ": " + ", ".join(
                f"{role} at http://127.0.0.1:{getattr(parsed, role).options.http_port}" for role in roles))
            current = settings.workspaces.get(ws.name)
            if current is not None and current.domain:
                try:
                    await workspaceops.publish(job, current)
                except JobFailed as exc:
                    job.log(f"The instance runs, its names are not published: {exc}")

        job = jobs.submit(f"Create {'demo ' if demo else ''}{name} from {template.name}",
                          [f"{name}/{role}" for role in roles], f"manual: {me}", action, workspace=ws.name)
        return {"job": job.id}

    @app.post("/api/workspaces/{workspace}/instances/delete", dependencies=[Depends(admin)])
    async def instance_delete(workspace: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """An instance of the workspace removed: its containers, data and
        folders, then its server."""
        ws = a_workspace(workspace)
        name = str(payload.get("server") or "")
        prefix = f"{ws.name}-"
        if name not in ws.servers or not name.startswith(prefix) or name not in settings.servers:
            return refuse(f"No instance {name} in workspace {ws.name}", status.HTTP_404_NOT_FOUND)
        if server_busy(name):
            return refuse(f"A job is running on {name}: try again when it ends")
        instance = name[len(prefix):]

        async def action(job):
            try:
                await workspaceops.remove_instance(job, ws, instance)
            except JobFailed as exc:
                # a server whose folder is gone already: only the server is left to remove
                if f"no instance {instance} in workspace {ws.name}" not in str(exc):
                    raise
                job.log(f"No folder {instance} on the disk of workspace {ws.name}: only the server is removed")
            async with config_lock:
                error = await store({k: v for k, v in settings.servers.items() if k != name})
            if error is not None:
                raise JobFailed(f"the instance is removed, but the servers file was not written: {error.body.decode()}")
            await rename_in_workspaces(name, None)
            job.log(f"Server {name} removed")
            current = settings.workspaces.get(ws.name)
            if current is not None:
                try:
                    await workspaceops.publish(job, current)
                except JobFailed as exc:
                    job.log(f"The names of the workspace are not published again: {exc}")

        job = jobs.submit(f"Remove {name}", [f"{name}/{role}" for role in instance_roles(settings.servers[name])],
                          f"manual: {me}", action, workspace=ws.name)
        return {"job": job.id}

    @app.post("/api/workspaces/{workspace}/instances/left/remove", dependencies=[Depends(admin)])
    async def instance_left_remove(workspace: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """An instance folder left on the workspace's disk with no server (a
        failed creation, a server deleted before): its containers, data and
        folder removed, then the names published again without it."""
        ws = a_workspace(workspace)
        instance = str(payload.get("instance") or "")
        left = await asyncio.to_thread(workspaceops.left_on_disk, ws, settings.servers)
        found = next((item for item in left or [] if item["instance"] == instance), None)
        if found is None:
            return refuse(f"No instance {instance} left on the disk of workspace {ws.name}", status.HTTP_404_NOT_FOUND)
        name = found["server"]
        if server_busy(name):
            return refuse(f"A job is running on {name}: try again when it ends")

        async def action(job):
            await workspaceops.remove_instance(job, ws, instance)
            job.log(f"Instance {instance} removed from the disk of workspace {ws.name}")
            current = settings.workspaces.get(ws.name)
            if current is not None:
                try:
                    await workspaceops.publish(job, current)
                except JobFailed as exc:
                    job.log(f"The names of the workspace are not published again: {exc}")

        job = jobs.submit(f"Remove {name} left on disk", [f"{name}/{role}" for role in found["roles"]],
                          f"manual: {me}", action, workspace=ws.name)
        return {"job": job.id}

    @app.post("/api/workspaces/{workspace}/web/save", dependencies=[Depends(admin)])
    async def web_save(workspace: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """The names of the workspace (its admins): the main instance, the
        subdomains, where the certificate comes from; then a job publishes them."""
        async with workspaces_lock:
            ws = a_workspace(workspace)
            data = {**ws.to_dict(), "main": payload.get("main") or "",
                    "subdomains": payload.get("subdomains") or {}, "certificate": payload.get("certificate")}
            try:
                found = parse_workspaces({**{n: w.to_dict() for n, w in settings.workspaces.items()}, workspace: data},
                                         settings.storage_roots)
            except ConfigError as exc:
                return refuse(str(exc))
            ws = found[workspace]
            refused = await store_workspaces(found)
            if refused:
                return refused
        if not ws.domain or not ws.instances():
            return {"ok": True}
        return {"ok": True, "job": submit_publish(ws, f"manual: {me}").id}

    @app.post("/api/workspaces/{workspace}/web/publish", dependencies=[Depends(admin)])
    async def web_publish(workspace: str, me: Principal = Depends(current_user)):
        """The names published again (after the DNS records were made, a certificate failed)."""
        ws = a_workspace(workspace)
        if not ws.storage:
            return refuse(f"Workspace {ws.name} has no storage: the machine's admins set it")
        return {"job": submit_publish(ws, f"manual: {me}").id}

    @app.post("/api/workspaces/{workspace}/web/certificate", dependencies=[Depends(admin)])
    async def web_certificate(workspace: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """The customer's own certificate (PEM, with its chain) and key; the
        names are then published with it."""
        ws = a_workspace(workspace)
        if ws.certificate != "own":
            return refuse("The workspace takes its certificate from Let's Encrypt: choose its own certificate first")
        ok, out = await workspaceops.own_certificate(ws, str(payload.get("certificate") or ""),
                                                     str(payload.get("key") or ""))
        if not ok:
            return refuse(out.removeprefix("workspace-helper: "))
        try:
            made = json.loads(out.splitlines()[-1])
        except (ValueError, IndexError):
            made = {}
        return {"ok": True, **made, "job": submit_publish(ws, f"manual: {me}").id}

    def workspace_instance(ws: Workspace, payload: dict):
        """(server name, instance) of a request on an instance of ws; a response when refused."""
        name = str(payload.get("server") or "")
        prefix = f"{ws.name}-"
        if name not in ws.servers or not name.startswith(prefix) or name not in settings.servers:
            return refuse(f"No instance {name} in workspace {ws.name}", status.HTTP_404_NOT_FOUND)
        if not instance_roles(settings.servers[name]):
            return refuse(f"{name} has no production nor test")
        if server_busy(name):
            return refuse(f"A job is running on {name}: try again when it ends")
        return name, name[len(prefix):]

    def repository_rows(repos) -> list[dict]:
        return [{"name": r.name, "path": str(r.path), "branch": r.branch, "remote": r.remote} for r in repos]

    async def set_repositories(name: str, repositories: dict[str, list[dict]]):
        """The repositories of the roles in the servers file; the server as it is then."""
        async with config_lock:
            data = server_to_dict(settings.servers[name])
            for role, repos in repositories.items():
                data[role]["repositories"] = repos
            try:
                parsed = parse_servers({name: data}, settings.logs_dir)[name]
            except ConfigError as exc:
                raise JobFailed(str(exc)) from None
            error = await store({**settings.servers, name: parsed})
        if error is not None:
            raise JobFailed(f"the servers file was not written: {error.body.decode()}")
        return settings.servers[name]

    @app.post("/api/workspaces/{workspace}/repositories/add", dependencies=[Depends(admin)])
    async def repository_add(workspace: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """A customer's repository (https, the workspace's git credentials)
        cloned into production and test of an instance, each on its branch
        (a test branch is merged into production's as for every server),
        named in their odoo.conf, both restarted: its modules can then be
        installed from Odoo's Apps. A demo instance has its test only."""
        ws = a_workspace(workspace)
        found = workspace_instance(ws, payload)
        if not isinstance(found, tuple):
            return found
        name, instance = found
        roles = instance_roles(settings.servers[name])
        repo, url = str(payload.get("name") or "").strip(), str(payload.get("url") or "").strip()
        branches = {role: str(payload.get(f"{role}_branch") or "").strip() for role in roles}
        try:
            for branch in branches.values():
                workspaceops.check_repository(repo, url, branch)
        except JobFailed as exc:
            return refuse(str(exc))
        server = settings.servers[name]
        if any(r.name == repo for role in roles for r in getattr(server, role).repositories):
            return refuse(f"{name} has a repository {repo} already")

        async def action(job):
            options = gitcredentials.options_for(settings, name)
            current = {role: list(getattr(server, role).repositories) for role in roles}
            cloned = {}
            try:
                for role in roles:
                    cloned[role] = await workspaceops.clone(job, ws, instance, role, repo, url, branches[role], options)
                for role in roles:
                    await workspaceops.write_conf(job, ws, instance, role, [*(r.name for r in current[role]), repo])
                done = await set_repositories(name, {role: [*repository_rows(current[role]), {
                    "name": repo, "path": str(cloned[role]), "branch": branches[role], "remote": "origin"}]
                    for role in roles})
            except BaseException:
                for role in roles:
                    await workspaceops.write_conf(job, ws, instance, role, [r.name for r in current[role]])
                    if role in cloned:
                        workspaceops.remove_clone(cloned[role])
                raise
            for role in roles:
                await ops.restart(job, getattr(done, role))
            job.log(f"{repo} is in {name}: install its modules from Odoo's Apps")

        job = jobs.submit(f"Add repository {repo} to {name}", [f"{name}/{role}" for role in roles],
                          f"manual: {me}", action)
        return {"job": job.id}

    @app.post("/api/workspaces/{workspace}/repositories/remove", dependencies=[Depends(admin)])
    async def repository_remove(workspace: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """A customer's repository out of an instance: out of the odoo.conf
        and of the server, both roles restarted, the clones deleted."""
        ws = a_workspace(workspace)
        found = workspace_instance(ws, payload)
        if not isinstance(found, tuple):
            return found
        name, instance = found
        roles = instance_roles(settings.servers[name])
        repo = str(payload.get("name") or "")
        server = settings.servers[name]
        if not any(r.name == repo for role in roles for r in getattr(server, role).repositories):
            return refuse(f"{name} has no repository {repo}", status.HTTP_404_NOT_FOUND)

        async def action(job):
            kept = {role: [r for r in getattr(server, role).repositories if r.name != repo] for role in roles}
            for role in roles:
                await workspaceops.write_conf(job, ws, instance, role, [r.name for r in kept[role]])
            done = await set_repositories(name, {role: repository_rows(kept[role]) for role in roles})
            for role in roles:
                await ops.restart(job, getattr(done, role))
                workspaceops.remove_clone(workspaceops.addons_folder(ws, instance, role) / repo)
            job.log(f"{repo} removed from {name}")

        job = jobs.submit(f"Remove repository {repo} from {name}", [f"{name}/{role}" for role in roles],
                          f"manual: {me}", action)
        return {"job": job.id}

    def instance_template(ws: Workspace, instance: str):
        """The template an instance was made from (the higher version installed), or None."""
        try:
            meta = json.loads((workspaceops.storage_path(ws) / ws.name / instance / workspacehelper.INSTANCE_FILE).read_text())
        except (OSError, ValueError):
            return None
        return workspaceops.templates().get(str(meta.get("template") or ""))

    def role_parameters(ws: Workspace, instance: str, role: str) -> dict | None:
        """What the page shows of a role: each parameter with its value (a
        password: whether it is set), the debug switch."""
        template = instance_template(ws, instance)
        if template is None or not template.parameters:
            return None
        state = workspacehelper.role_state(workspaceops.storage_path(ws) / ws.name / instance / role)
        rows = []
        for param in template.parameters:
            value = state["parameters"].get(param.name, param.default)
            bounds = ws.parameter_bounds.get(param.name) or [param.min, param.max]
            rows.append({**param.to_dict(), "min": bounds[0], "max": bounds[1],
                         "value": "" if param.type == "password" else value,
                         "set": bool(value) if param.type == "password" else None})
        return {"parameters": rows, "debug": state["debug"]}

    @app.post("/api/workspaces/{workspace}/parameters/save", dependencies=[Depends(admin)])
    async def parameters_save(workspace: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """The editable Odoo parameters and the debug log of a role of an
        instance: checked against the template's bounds or the workspace's,
        and workers x limit_memory_hard against the workspace's memory; the
        helper writes its odoo.conf again, the role is restarted (and the
        workspace's names published again: the websocket follows workers)."""
        ws = a_workspace(workspace)
        found = workspace_instance(ws, payload)
        if not isinstance(found, tuple):
            return found
        name, instance = found
        role = str(payload.get("role") or "")
        roles = instance_roles(settings.servers[name])
        if role not in roles:
            return refuse(f"The role is {' or '.join(roles)}")
        template = await asyncio.to_thread(instance_template, ws, instance)
        if template is None:
            return refuse(f"{name} was not made from a template installed here")
        given = {str(k): v for k, v in (payload.get("parameters") or {}).items()}
        saved = workspacehelper.role_state(workspaceops.storage_path(ws) / ws.name / instance / role)["parameters"]
        for param in template.parameters:
            # a password left empty keeps the one saved
            if param.type == "password" and not str(given.get(param.name) or "") and saved.get(param.name):
                given[param.name] = saved[param.name]
        bounds = {k: tuple(v) for k, v in ws.parameter_bounds.items()}
        try:
            values = template.parameter_values(given, bounds)
        except stacktemplates.TemplateError as exc:
            return refuse(str(exc))
        memory = ws.limits.get("memory_gb")
        workers, hard = values.get("workers") or 0, values.get("limit_memory_hard") or 0
        if memory and workers and workers * hard > memory * 1024:
            return refuse(f"{workers} workers x {hard} MB is more than the workspace's {memory:g} GB: the kernel "
                          "would kill Odoo instead of Odoo stopping one request")
        debug = bool(payload.get("debug"))

        async def action(job):
            await workspaceops._helper(job, "conf", ws.name, ws.storage, instance, role, json.dumps(
                {"parameters": given, "debug": debug, "bounds": ws.parameter_bounds}))
            await ops.restart(job, getattr(settings.servers[name], role))
            current = settings.workspaces.get(ws.name)
            if current is not None and current.domain:
                try:
                    await workspaceops.publish(job, current)
                except JobFailed as exc:
                    job.log(f"The names of the workspace are not published again: {exc}")
            if not workers and values.get("limit_time_cpu"):
                job.log("Note: with workers = 0 Odoo does not apply limit_time_cpu (only with workers)")

        job = jobs.submit(f"Odoo parameters of {name}/{role}", [f"{name}/{role}"], f"manual: {me}", action)
        return {"job": job.id}

    def only_here(user: str, workspace: str) -> bool:
        """user is a user of workspaces only, and of this one only: its
        workspace's admins may change its password and delete it."""
        return (settings.user_role(user) == WORKSPACE_ROLE and user not in settings.fixed.users
                and [ws for ws, _ in settings.memberships(user)] == [workspace])

    @app.post("/api/workspaces/{workspace}/members/save", dependencies=[Depends(admin)])
    async def member_save(workspace: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """A workspace's admin creates a user of it (new: true, with a
        password: a user of workspaces only), changes a member's role, and
        the password of a member of this workspace only."""
        name, role = str(payload.get("name") or "").strip(), str(payload.get("role") or "")
        password, new = str(payload.get("password") or ""), bool(payload.get("new"))
        if role not in ACCESS_ROLES:
            return refuse(f"The role must be one of {', '.join(ACCESS_ROLES)}")
        async with access_lock, workspaces_lock:
            ws = a_workspace(workspace)
            if new:
                refused = check_name("User", name, settings.fixed.users, settings.users, True)
                if refused:
                    return refused
                if len(password) < _MIN_PASSWORD:
                    return refuse(f"The password needs at least {_MIN_PASSWORD} characters")
            else:
                if name not in ws.members:
                    return refuse(f"{name} is not a user of {workspace}", status.HTTP_404_NOT_FOUND)
                if me.kind == "user" and name == me.name and role != ws.members[name]:
                    return refuse("You cannot change your own role")
                if password and not only_here(name, workspace):
                    return refuse(f"{name} is also a user of other workspaces or of the machine: "
                                  "ask the administrator of the machine for its password")
                if password and len(password) < _MIN_PASSWORD:
                    return refuse(f"The password needs at least {_MIN_PASSWORD} characters")
            if new or password:
                web = web_copy()
                web.users[name] = await asyncio.to_thread(hash_password, password)
                if new:
                    web.roles[name] = WORKSPACE_ROLE
                refused = await store_access(web)
                if refused:
                    return refused
            found = dict(settings.workspaces)
            found[workspace] = dataclasses.replace(ws, members={**ws.members, name: role})
            return await store_workspaces(found) or {"ok": True}

    @app.post("/api/workspaces/{workspace}/members/delete", dependencies=[Depends(admin)])
    async def member_delete(workspace: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """Out of the workspace; a user of this workspace only is deleted."""
        name = str(payload.get("name") or "")
        async with access_lock, workspaces_lock:
            ws = a_workspace(workspace)
            if name not in ws.members:
                return refuse(f"{name} is not a user of {workspace}", status.HTTP_404_NOT_FOUND)
            if me.kind == "user" and name == me.name:
                return refuse("You cannot remove yourself")
            delete_user = only_here(name, workspace)
            found = dict(settings.workspaces)
            found[workspace] = dataclasses.replace(ws, members={n: r for n, r in ws.members.items() if n != name})
            refused = await store_workspaces(found)
            if refused:
                return refused
            if delete_user:
                web = web_copy()
                web.users.pop(name, None)
                web.roles.pop(name, None)
                refused = await store_access(web)
                if refused:
                    return refused
            return {"ok": True, "deleted": delete_user}

    # --- users, links and MCP tokens ------------------------------------

    access_lock = asyncio.Lock()

    def web_copy() -> Access:
        web = settings.web
        return Access(dict(web.users), dict(web.roles), dict(web.tokens), dict(web.links), dict(web.token_roles),
                      set(web.disabled), dict(web.sandbox_mb), dict(web.emails))

    async def store_access(web: Access):
        """Write the users file and make it current; a response on error."""
        try:
            await asyncio.to_thread(save_access, settings.users_file, web)
        except OSError as exc:
            return refuse(f"Cannot write {settings.users_file}: {exc}", 500)
        settings.set_web_access(web)
        authenticator.update(settings.users, settings.tokens, link_hashes())
        return None

    def other_admins(name: str) -> int:
        """The admins besides name who can log in (a disabled one cannot)."""
        return sum(1 for n in settings.users
                   if n != name and settings.user_role(n) == "admin" and not settings.user_disabled(n))

    def check_name(kind: str, name: str, fixed: dict, current: dict, new: bool):
        """None when name may be created (new) or edited, a response otherwise."""
        if not _ACCESS_NAME.fullmatch(name):
            return refuse("A name is 1-64 letters, digits or . _ @ -")
        if name in fixed:
            return refuse(f"{kind} {name} is set in the main configuration: change it there")
        if new and name in current:
            return refuse(f"A {kind.lower()} named {name} already exists")
        if not new and name not in current:
            return refuse(f"No {kind.lower()} {name}", status.HTTP_404_NOT_FOUND)
        return None

    def check_role(role: str, roles: tuple[str, ...] = ACCESS_ROLES):
        return None if role in roles else refuse(f"The role must be one of {', '.join(roles)}")

    @app.get("/users", dependencies=[Depends(admin)])
    async def users_page(request: Request):
        fixed = settings.fixed
        return _TEMPLATES.TemplateResponse(
            request,
            "users.html",
            {
                "users": [{"name": n, "role": settings.user_role(n), "fixed": n in fixed.users,
                           "disabled": settings.user_disabled(n), "sandbox_mb": settings.user_sandbox_mb(n),
                           "shells": live_shells.count(n), "email": settings.user_email(n)}
                          for n in sorted(settings.users)],
                "sandbox_limits": SANDBOX_MB_LIMITS,
                "links": [{"name": n, "role": link.role, "fixed": n in fixed.links, "user": link.user}
                          for n, link in sorted(settings.links.items())],
                # who a link may act as: a user who may log in here (not of workspaces only)
                "link_users": sorted(n for n in settings.users if settings.user_role(n) in ACCESS_ROLES),
                "links_of": {u: sorted(n for n, link in settings.links.items() if link.user == u)
                             for u in settings.users},
                "tokens": [{"name": n, "role": settings.token_role(n), "fixed": n in fixed.tokens}
                           for n in sorted(settings.tokens)],
                "users_file": settings.users_file,
                "banned": bans.all(),
                "ban_rule": {"after": BAN_AFTER, "lock_minutes": LOCK // 60},
                "roles": ACCESS_ROLES,
                "user_roles": USER_ROLES,
            },
        )

    @app.get("/help", dependencies=[Depends(developer)])
    async def help_page(request: Request):
        """How to create a link and how to connect an MCP client."""
        # seen through a link, the address the browser knows is the other instance's
        base = "https://<address of this OmniaCLI>" if prefix_of(request) else str(request.base_url).rstrip("/")
        return _TEMPLATES.TemplateResponse(request, "help.html", {"base_url": base})

    @app.get("/plugins", dependencies=[Depends(admin)])
    async def plugins_page(request: Request):
        """The plugins found, those disabled with the reason, and the servers
        whose plugin is missing."""
        found = plugins.registry().found
        count = {}
        for srv in settings.servers.values():
            count[srv.type] = count.get(srv.type, 0) + 1
        missing = [srv for srv in settings.servers.values() if srv.missing_plugin]
        # the types of virtual machine, and how many machines each has
        vm_count = {}
        try:
            for vm in virtualmachines.load(settings.virtual_machines_file, plugins.vm_types().plugins).values():
                vm_count[vm.type] = vm_count.get(vm.type, 0) + 1
        except ConfigError:
            pass
        return _TEMPLATES.TemplateResponse(
            request, "plugins.html",
            {"found": found, "count": count, "missing": missing, "api_version": PLUGIN_API,
             "vm_found": plugins.vm_types().found, "vm_count": vm_count, "vm_api_version": VM_TYPE_API,
             "vm_group": VM_ENTRY_POINT_GROUP,
             "group": ENTRY_POINT_GROUP, "route_errors": route_errors,
             "source": settings.plugin_source,
             "sudoers": pluginstore.sudoers_line(pwd.getpwuid(os.getuid()).pw_name),
             "systemd": bool(os.environ.get("INVOCATION_ID"))},
        )

    def installed_plugins() -> dict[str, str]:
        """{plugin name: version of its package} of the plugins found."""
        return {i.name: i.version for i in plugins.registry().found}

    @app.get("/api/plugins/available", dependencies=[Depends(admin)])
    async def plugins_available():
        """The plugins published for download (signed), with the version loaded here."""
        try:
            found = await pluginstore.available(settings.plugin_source)
        except pluginstore.StoreError as exc:
            return refuse(str(exc), status.HTTP_502_BAD_GATEWAY)
        loaded = installed_plugins()
        return {"index": settings.plugin_source.index,
                "plugins": [{**p, "installed": loaded.get(p["name"])} for p in found]}

    @app.post("/api/plugins/{name}/install")
    async def plugin_install(name: str, user: Principal = Depends(admin)):
        """Download a published plugin, check it, and install it through the
        root helper; OmniaCLI loads it once restarted."""
        try:
            found = {p["name"]: p for p in await pluginstore.available(settings.plugin_source)}
        except pluginstore.StoreError as exc:
            return refuse(str(exc), status.HTTP_502_BAD_GATEWAY)
        plugin = found.get(name)
        if plugin is None:
            return refuse(f"The index publishes no plugin {name}", status.HTTP_404_NOT_FOUND)
        if plugin.get("error"):
            return refuse(f"{name}: {plugin['error']}")

        async def action(job):
            manifest = await pluginstore.download(job, settings.plugin_source, plugin,
                                                  pluginstore.plugins_dir(settings.jobs_dir))
            await ops.run(job, pluginstore.install_command(name), timeout=pluginstore.INSTALL_TIMEOUT)
            job.result = {"plugin": name, "version": manifest["version"], "restart": True}
            job.log(f"{name} {manifest['version']} installed: it is loaded when OmniaCLI restarts "
                    "(Restart OmniaCLI on the Plugins page)")

        job = jobs.submit(f"Install plugin {name} {plugin.get('version', '')}".strip(), ["omniacli/plugins"],
                          f"manual: {user}", action)
        return {"job": job.id}

    @app.post("/api/omniacli/restart")
    async def omniacli_restart(user: Principal = Depends(admin)):
        """Restart OmniaCLI (a plugin installed is loaded): it exits, and
        systemd starts it again (Restart=on-failure)."""
        if not os.environ.get("INVOCATION_ID"):
            return refuse("OmniaCLI is not run by systemd here: restart it yourself")
        running = [j.title for j in jobs.recent(500) if not j.finished_flag]
        if running:
            return refuse(f"Jobs are running ({', '.join(running[:3])}): restart when they end")
        logging.getLogger(__name__).warning("restart asked by %s", user)
        asyncio.get_running_loop().call_later(1.0, os._exit, 75)
        return {"ok": True}

    @app.get("/access", dependencies=[Depends(admin)])
    async def access_page(request: Request, q: str = ""):
        """The access log: logins, failed logins and MCP calls, the newest first."""
        entries = await asyncio.to_thread(access_log.recent, 5000)
        found = [e for e in entries if matches(" ".join(str(v) for v in e.values()), q)]
        return _TEMPLATES.TemplateResponse(
            request, "access.html",
            {"entries": found[:500], "total": len(found), "q": q, "log_file": access_log.path,
             "failed_file": access_log.failed_path},
        )

    @app.post("/api/access/users/save")
    async def user_save(payload: dict = Body(...), me: Principal = Depends(admin)):
        """Create a user (new: true, with a password) or change its role and,
        when given, its password, whether it is disabled and the size of its
        shell sandbox (MB: never smaller than it is; a new user gets the
        default of the Options page when none is given)."""
        name, role = str(payload.get("name") or "").strip(), str(payload.get("role") or "")
        password, new = str(payload.get("password") or ""), bool(payload.get("new"))
        disabled = payload.get("disabled", False)
        size = payload.get("sandbox_mb")
        # None: kept; "": none
        email = payload.get("email")
        if email is not None:
            email = str(email).strip()
            if email and not USER_EMAIL.fullmatch(email):
                return refuse(f"{email} is not an email address")
        if disabled not in (True, False):
            return refuse("disabled must be true or false")
        if size in (None, ""):
            size = None
        elif isinstance(size, bool) or not isinstance(size, int) or not (
                SANDBOX_MB_LIMITS[0] <= size <= SANDBOX_MB_LIMITS[1]):
            return refuse(f"The sandbox is {SANDBOX_MB_LIMITS[0]} to {SANDBOX_MB_LIMITS[1]} MB")
        async with access_lock:
            web = web_copy()
            refused = (check_name("User", name, settings.fixed.users, settings.users, new)
                       or check_role(role, USER_ROLES))
            if refused:
                return refused
            if (new or password) and len(password) < _MIN_PASSWORD:
                return refuse(f"The password needs at least {_MIN_PASSWORD} characters")
            if not new:
                if me.kind == "user" and name == me.name and role != me.role:
                    return refuse("You cannot change your own role")
                if role != "admin" and settings.user_role(name) == "admin" and not other_admins(name):
                    return refuse(f"{name} is the last admin")
                if disabled and me.kind == "user" and name == me.name:
                    return refuse("You cannot disable yourself")
                if disabled and settings.user_role(name) == "admin" and not other_admins(name):
                    return refuse(f"{name} is the last admin")
                if size is not None and size < settings.user_sandbox_mb(name):
                    return refuse(f"The sandbox of {name} is {settings.user_sandbox_mb(name)} MB: "
                                  "a disk is not made smaller")
            was_disabled = settings.user_disabled(name)
            if password:
                web.users[name] = await asyncio.to_thread(hash_password, password)
            web.roles[name] = role
            if new and size is None:
                size = settings.options.sandbox_default_mb
            if size is not None:
                web.sandbox_mb[name] = size
            if email:
                web.emails[name] = email
            elif email is not None:
                web.emails.pop(name, None)
            if disabled:
                web.disabled.add(name)
            else:
                web.disabled.discard(name)
            refused = await store_access(web)
            if refused:
                return refused
            if disabled:
                live_shells.close(name, "the user is disabled")
            warning = ""
            if not new and disabled != was_disabled and settings.machine != MACHINE_DEVELOPMENT:
                # its sandbox's account too (no login, its processes killed);
                # OmniaCLI refuses a disabled user's shell by itself anyway
                try:
                    await (sandboxops.disable(name) if disabled else sandboxops.enable(name))
                except sandboxops.SandboxError as exc:
                    warning = f"The sandbox of {name} was not {'disabled' if disabled else 'enabled'}: {exc}"
                    _logger.warning("%s", warning)
            return {"ok": True, **({"warning": warning} if warning else {})}

    @app.post("/api/access/banned/unban", dependencies=[Depends(admin)])
    async def unban(payload: dict = Body(...)):
        ip = str(payload.get("ip") or "").strip()
        if not bans.unban(ip):
            return refuse(f"{ip or 'No address'} is not banned")
        return {"ok": True}

    @app.post("/api/access/users/delete")
    async def user_delete(payload: dict = Body(...), me: Principal = Depends(admin)):
        name = str(payload.get("name") or "")
        async with access_lock:
            refused = check_name("User", name, settings.fixed.users, settings.users, False)
            if refused:
                return refused
            if me.kind == "user" and name == me.name:
                return refuse("You cannot delete yourself")
            if settings.user_role(name) == "admin" and not other_admins(name):
                return refuse(f"{name} is the last admin")
            warning = ""
            if settings.machine != MACHINE_DEVELOPMENT:
                # its sandbox and disk first: one that cannot be deleted keeps the user
                try:
                    await sandboxops.delete(name)
                except sandboxops.SandboxError as exc:
                    if not exc.refused:
                        return refuse(f"The sandbox of {name} is not deleted, nor is the user: {exc}", 500)
                    warning = f"The sandbox of {name}, if it has one, is not deleted: {exc}"
                    _logger.warning("%s", warning)
            live_shells.close(name, "the user is deleted")
            web = web_copy()
            # the links that acted as it act as nobody: they open no sandbox
            for link_name, link in list(web.links.items()):
                if link.user == name:
                    web.links[link_name] = LinkAccess(link.token, link.role)
            del web.users[name]
            web.roles.pop(name, None)
            web.disabled.discard(name)
            web.sandbox_mb.pop(name, None)
            web.emails.pop(name, None)
            refused = await store_access(web)
            if refused:
                return refused
            return {"ok": True, **({"warning": warning} if warning else {})}

    @app.post("/api/access/links/save", dependencies=[Depends(admin)])
    async def link_save(payload: dict = Body(...)):
        """Create a link (new: true; its token is in the answer, once) or
        change its role and the local user it acts as ("": none)."""
        name, role = str(payload.get("name") or "").strip(), str(payload.get("role") or "")
        user = str(payload.get("user") or "").strip()
        new = bool(payload.get("new"))
        async with access_lock:
            refused = check_name("Link", name, settings.fixed.links, settings.links, new) or check_role(role)
            if refused:
                return refused
            if user and (user not in settings.users or settings.user_role(user) not in ACCESS_ROLES):
                return refuse(f"No user {user} here who may log in: a link acts as one of them, or as none")
            web = web_copy()
            token = new_token() if new else None
            web.links[name] = LinkAccess(hash_token(token) if token else web.links[name].token, role, user)
            return await store_access(web) or {"ok": True, "token": token}

    @app.post("/api/access/tokens/save", dependencies=[Depends(admin)])
    async def token_save(payload: dict = Body(...)):
        """Create an MCP token (new: true; it is in the answer, once) or change its role."""
        name = str(payload.get("name") or "").strip()
        role = str(payload.get("role") or TOKEN_DEFAULT_ROLE)
        new = bool(payload.get("new"))
        async with access_lock:
            refused = check_name("Token", name, settings.fixed.tokens, settings.tokens, new) or check_role(role)
            if refused:
                return refused
            web = web_copy()
            token = new_token() if new else None
            if token:
                web.tokens[name] = hash_token(token)
            web.token_roles[name] = role
            return await store_access(web) or {"ok": True, "token": token}

    @app.post("/api/access/{kind}/delete", dependencies=[Depends(admin)])
    async def access_delete(kind: str, payload: dict = Body(...)):
        """Revoke a link or an MCP token."""
        if kind not in ("links", "tokens"):
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No {kind}")
        name = str(payload.get("name") or "")
        label = "Link" if kind == "links" else "Token"
        async with access_lock:
            fixed, current = getattr(settings.fixed, kind), getattr(settings, kind)
            refused = check_name(label, name, fixed, current, False)
            if refused:
                return refused
            web = web_copy()
            del getattr(web, kind)[name]
            if kind == "tokens":
                web.token_roles.pop(name, None)
            return await store_access(web) or {"ok": True}

    # --- links to other OmniaCLI instances -------------------------------

    links_lock = asyncio.Lock()

    def a_link(name: str) -> LinkTarget:
        link = settings.link_targets.get(name)
        if link is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No link {name}")
        return link

    def may_use(link: LinkTarget, me: Principal) -> bool:
        """The one rule of the links' users: an admin here uses every link,
        another user one that lists it (Links page)."""
        return me.kind == "user" and link.usable_by(me.name, me.can("admin"))

    def usable_links(me: Principal) -> dict[str, LinkTarget]:
        return {n: link for n, link in settings.link_targets.items() if may_use(link, me)}

    def a_usable_link(name: str, me: Principal) -> LinkTarget:
        """A link me may use: 404 none, 403 not for me."""
        if me.kind != "user":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a user who logs in here may use a link")
        link = a_link(name)
        if not may_use(link, me):
            raise HTTPException(status.HTTP_403_FORBIDDEN,
                                f"The link {name} is not yours to use: an admin adds you to its users (Links page)")
        return link

    async def store_links(links: dict[str, LinkTarget]):
        try:
            await asyncio.to_thread(save_links, settings.links_file, links)
        except OSError as exc:
            return refuse(f"Cannot write {settings.links_file}: {exc}", 500)
        settings.link_targets = links
        ssh_tunnels.sync(links)
        return None

    @app.get("/links", dependencies=[Depends(admin)])
    async def links_page(request: Request):
        public = sshlinks.public_key(ssh_tunnels.folder)
        ssh = {}
        for link in settings.link_targets.values():
            if link.ssh is not None:
                ssh[link.name] = {"status": ssh_tunnels.status(link.name), "fingerprint": sshlinks.fingerprint(
                    link.ssh.host_key), "line": sshlinks.authorized_line(public, link) if public else "",
                    "block": sshlinks.sshd_block(link)}
        return _TEMPLATES.TemplateResponse(
            request, "links.html",
            {"links": list(settings.link_targets.values()), "links_file": settings.links_file,
             "public_key": public, "ssh": ssh,
             # who may be given a link: the users who log in here and are no admins (they use every link)
             "link_users": sorted(n for n in settings.users if settings.user_role(n) in ("user", "developer"))},
        )

    @app.post("/api/links/ssh/key", dependencies=[Depends(admin)])
    async def link_ssh_key():
        """OmniaCLI's SSH key for the links through SSH, made the first time."""
        try:
            return {"ok": True, "public_key": await sshlinks.ensure_key(ssh_tunnels.folder)}
        except (sshlinks.SshError, OSError) as exc:
            return refuse(str(exc), 500)

    @app.post("/api/links/ssh/host-key", dependencies=[Depends(admin)])
    async def link_ssh_host_key(payload: dict = Body(...)):
        """The SSH server's key, to be compared with the customer's before saving."""
        port = payload.get("port") or 22
        if isinstance(port, bool) or not str(port).isdigit():
            return refuse(f"{port!r} is not a port")
        try:
            key = await sshlinks.fetch_host_key(str(payload.get("host") or "").strip(), int(port))
        except sshlinks.SshError as exc:
            return refuse(str(exc))
        return {"ok": True, "host_key": key, "fingerprint": sshlinks.fingerprint(key)}

    @app.post("/api/links/save", dependencies=[Depends(admin)])
    async def link_target_save(payload: dict = Body(...)):
        """Create a link (new: true) or change it; a blank token keeps the one saved."""
        name, new = str(payload.get("name") or "").strip(), bool(payload.get("new"))
        async with links_lock:
            if new and name in settings.link_targets:
                return refuse(f"A link named {name} already exists")
            if not new and name not in settings.link_targets:
                return refuse(f"No link {name}", status.HTTP_404_NOT_FOUND)
            data = {k: payload.get(k) for k in ("url", "token", "ca_file", "ssh", "users")}
            if not new and not str(data["token"] or "").strip():
                data["token"] = settings.link_targets[name].token
            try:
                link = parse_link(name, data)
            except ConfigError as exc:
                return refuse(str(exc))
            return await store_links({**settings.link_targets, name: link}) or {"ok": True}

    @app.post("/api/links/delete", dependencies=[Depends(admin)])
    async def link_target_delete(payload: dict = Body(...)):
        name = str(payload.get("name") or "")
        async with links_lock:
            a_link(name)
            links = {k: v for k, v in settings.link_targets.items() if k != name}
            return await store_links(links) or {"ok": True}

    @app.post("/api/links/{name}/test")
    async def link_target_test(name: str, me: Principal = Depends(admin)):
        """Ask the other instance who we are there: its version and our role."""
        link = a_link(name)
        tunnel = ssh_tunnels.status(name) if link.ssh is not None else None
        if tunnel is not None and tunnel["state"] != "up":
            return {"ok": False, "error": f"SSH tunnel {tunnel['state']}: {tunnel['detail'] or 'starting'}"}
        try:
            resp = await link_clients.client(link).get(
                "/api/info", headers=link_headers(link, me.name, me.role), timeout=LIST_TIMEOUT)
        except httpx.HTTPError as exc:
            return {"ok": False, "error": describe_error(exc)}
        if resp.status_code == 401:
            return {"ok": False, "error": "the other instance refused the token"}
        try:
            info = resp.json() if resp.status_code == 200 else None
        except ValueError:
            info = None
        if not info or info.get("app") != "OmniaCLI":
            return {"ok": False, "error": f"no OmniaCLI with links there (HTTP {resp.status_code})"}
        return {"ok": True, **info}

    def link_failure(request: Request, link: LinkTarget, message: str):
        """A link that cannot answer: JSON for the pages' scripts, a page otherwise."""
        if "text/html" not in request.headers.get("accept", ""):
            return JSONResponse({"error": f"link {link.name}: {message}"}, status_code=502)
        return error_page(request, 502, f"The linked instance at {link.url} did not answer: {message}.",
                          title=f"Link {link.name}", more=(("Links", "/links"),) if (
                              getattr(request.state, "user", None) and request.state.user.can("admin")) else ())

    @app.get("/links/{name}")
    async def link_root(name: str, me: Principal = Depends(current_user)):
        a_usable_link(name, me)
        return RedirectResponse(f"/links/{name}/", status.HTTP_307_TEMPORARY_REDIRECT)

    @app.api_route("/links/{name}/{path:path}", methods=["GET", "HEAD", "POST"])
    async def link_proxy(request: Request, name: str, path: str, me: Principal = Depends(current_user)):
        """The other instance's page or API, as the link, with at most our role."""
        link = a_usable_link(name, me)
        client = link_clients.client(link)
        headers = {k: request.headers[k] for k in _LINK_REQUEST_HEADERS if k in request.headers}
        # the body is passed on raw: ask only the encodings the browser accepts
        # (httpx would ask gzip by itself, and an nginx there would gzip)
        headers["accept-encoding"] = request.headers.get("accept-encoding", "identity")
        headers.update(link_headers(link, me.name, me.role))
        url = "/" + path + (f"?{request.url.query}" if request.url.query else "")
        # a page's read of a link that could not be reached a moment ago: told
        # at once, not after the connect timeout (the browser's few connections
        # to this instance would wait behind it, and every click with them)
        read = request.method in ("GET", "HEAD")
        if read and (why := link_clients.unreachable(link)):
            return link_failure(request, link, why)
        outgoing = client.build_request(request.method, url, headers=headers,
                                        content=await request.body() or None)
        try:
            resp = await client.send(outgoing, stream=True)
        except httpx.HTTPError as exc:
            if read:
                link_clients.answered(link, exc)
            return link_failure(request, link, describe_error(exc))
        if read:
            link_clients.answered(link)
        if resp.status_code == 401:
            await resp.aclose()
            return link_failure(request, link, "the other instance refused the token: ask for a new one")
        kept = {k: resp.headers[k] for k in _LINK_RESPONSE_HEADERS if k in resp.headers}
        return StreamingResponse(resp.aiter_raw(), status_code=resp.status_code, headers=kept,
                                 background=BackgroundTask(resp.aclose))

    # --- VirtualBox machines (vbox.py, docs/vms.md) ------------------------

    vm_lock = asyncio.Lock()

    def vbox_needed() -> None:
        if not vbox.available():
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                f"No VirtualBox here: {vbox.VBOXMANAGE} is not on the PATH of OmniaCLI's user")

    async def a_vm(vm: str) -> "vbox.Machine":
        vbox_needed()
        try:
            return await vbox.machine(vm)
        except vbox.VBoxError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No VM {vm}: {exc}") from None

    def vm_passwords() -> dict[str, dict]:
        try:
            return vbox.load_passwords(settings.vm_passwords_file)
        except vbox.VBoxError as exc:
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from None

    def vm_types() -> dict:
        return plugins.vm_types().plugins

    def virtual_machines() -> dict[str, "virtualmachines.VirtualMachine"]:
        try:
            return virtualmachines.load(settings.virtual_machines_file, vm_types())
        except ConfigError as exc:
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from None

    async def machine_account(vm: "virtualmachines.VirtualMachine", vm_type) -> str:
        """The account its commands run as, "" when none is saved (or its
        type uses none)."""
        if not vm_type.uses_credentials:
            return ""
        try:
            saved = vm_host.credentials(await vm_type.credentials_key(vm))
        except JobFailed:
            saved = None
        return (saved or {}).get("user", "") if (saved or {}).get("password") else ""

    async def vm_row(vm: "virtualmachines.VirtualMachine") -> dict:
        """A machine as its row shows it: its state read now."""
        expire_holds()
        vm_type = vm_types().get(vm.type)
        row = {"name": vm.name, "type": vm.type, "type_label": vm_type.label if vm_type else vm.type,
               "label": vm.label, "role": vm.role, "backup": vm.backup.to_dict() if vm.backup else None,
               "backup_text": str(vm.backup) if vm.backup else "", "error": vm.error,
               "describe": "", "state": "unknown", "detail": "", "ready": False,
               "can_poweroff": bool(vm_type and vm_type.can_poweroff),
               # a job of it runs, or a build holds it
               "busy": jobs.is_busy(vm.key) or vm.key in build_holding,
               # started for a command: shut down then if no other command comes
               "idle_until": datetime.datetime.fromtimestamp(idle_timers[vm.key][1]).isoformat(timespec="seconds")
               if vm.key in idle_timers else "",
               "commands": [{"name": c.name, "label": c.label, "script": c.script, "args": shlex.join(c.args),
                             "timeout": c.timeout} for c in vm.commands.values()],
               "can_run": bool(vm_type and vm_type.can_run_commands),
               "uses_credentials": bool(vm_type and vm_type.uses_credentials), "account": "",
               "settings": virtualmachines.to_dict(vm, vm_type),
               "can_share": bool(vm_type and vm_type.can_share), "shares_chosen": vm.shares,
               "shares": [{"name": sh.name, "letter": sh.letter}
                          for sh in vmshares.of_machine(vm.shares, shares_config())]}
        if vm.error:
            return row
        why = vm_type.available()
        row["describe"] = vm_type.describe(vm)
        if not why:
            row["account"] = await machine_account(vm, vm_type)
        if why:
            row.update(state="unknown", detail=why)
            return row
        try:
            now = await vm_type.state(vm)
        except Exception as exc:  # noqa: BLE001 - a type's bug must not break the page
            now = VmState("unknown", f"{type(exc).__name__}: {exc}")
        row.update(state=now.state, detail=now.detail, ready=now.ready)
        return row

    @app.get("/vms", dependencies=[Depends(admin)])
    async def vms_page(request: Request):
        if not _vm_page_offered() and not settings.virtual_machines_file.exists():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No type of virtual machine can be used here")
        error, found, vm_error = "", [], ""
        try:
            vms = virtualmachines.load(settings.virtual_machines_file, vm_types())
        except ConfigError as exc:
            vms, vm_error = {}, str(exc)
        with vbox.read_once():
            # every VM of VirtualBox read once, all together; the rows of the
            # machines then use what was read
            if vbox.available():
                try:
                    found = await vbox.machines()
                except vbox.VBoxError as exc:
                    error = str(exc)
            machines = list(await asyncio.gather(*(vm_row(vm) for vm in vms.values())))
        problems = virtualmachines.check_backups(vms, set(settings.link_targets))
        try:
            config = vmshares.load(settings.vm_shares_file)
            shares = [share_row(config, config.shares[n], vms) for n in sorted(config.shares)]
            shares_folder = str(config.folder)
        except ConfigError as exc:
            shares, shares_folder = [], ""
            problems = [*problems, str(exc)]
        try:
            storages = await storage_rows()
        except HTTPException as exc:
            storages, problems = [], [*problems, str(exc.detail)]
        backup_links = sorted({vm.backup.link for vm in vms.values() if vm.backup and vm.backup.link})
        by_vbox = {}
        for vm in vms.values():
            if vm.type in ("vbox_linux", "vbox_windows") and not vm.error:
                by_vbox.setdefault(vm.options["vm"], []).append(vm.name)
        rows = []
        if vbox.available():
            known = vm_passwords()
            for m in found:
                row = m.to_dict()
                row["password"] = m.uuid in known
                # a VM made here: its link, if it still exists
                link = (m.managed or {}).get("link")
                row["link"] = link if link in settings.link_targets else ""
                row["machines"] = by_vbox.get(m.name, []) + by_vbox.get(m.uuid, [])
                rows.append(row)
        types = [{"name": n, "label": t.label, "why": t.available(), "fields": t.fields(),
                  "uses_credentials": t.uses_credentials, "default_user": t.default_user}
                 for n, t in sorted(vm_types().items())]
        return _TEMPLATES.TemplateResponse(request, "vms.html", {
            "vms": rows, "error": error, "templates": [r for r in rows if r["template"] is not None],
            "passwords_file": settings.vm_passwords_file, "vbox": vbox.available(),
            "machines": machines, "vm_error": vm_error, "vm_problems": problems, "vm_types": types,
            "links": sorted(settings.link_targets), "machines_file": settings.virtual_machines_file,
            "shares": shares, "shares_folder": shares_folder, "shares_file": settings.vm_shares_file,
            "storages": storages, "storages_file": settings.vm_storages_file,
            "backup_links": backup_links, "letters": vmshares.LETTERS})

    # --- virtual machines (virtualmachines.py, docs/vms.md) ----------------

    vms_lock = asyncio.Lock()

    def a_machine(name: str) -> "virtualmachines.VirtualMachine":
        vm = virtual_machines().get(name)
        if vm is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No virtual machine {name}")
        return vm

    @app.get("/api/virtual-machines", dependencies=[Depends(admin)])
    async def vm_list():
        vms = virtual_machines()
        with vbox.read_once():
            machines = list(await asyncio.gather(*(vm_row(vm) for vm in vms.values())))
        return {"machines": machines,
                "problems": virtualmachines.check_backups(vms, set(settings.link_targets))}

    @app.get("/api/virtual-machines/load", dependencies=[Depends(admin)])
    async def vm_load(since: int = 0):
        """What each machine used lately (the Dashboard's rows): {cores,
        machines: {name: {running, points: [{t, cpu, rx, tx}], disks}}};
        cpu: percent of this computer's whole CPU."""
        return {"cores": sampler.cores, "interval": vm_sampler.INTERVAL, "machines": {
            name: {"running": vm_sampler.running.get(name, False), "points": vm_sampler.series(name, since),
                   "disks": vm_sampler.disks.get(name, [])}
            for name in virtual_machines()}}

    @app.post("/api/virtual-machines/save", dependencies=[Depends(admin)])
    async def vm_save(payload: dict = Body(...)):
        """Add a machine, or change one (original: its name before)."""
        original = str(payload.get("original") or "").strip()
        name = str(payload.get("name") or "").strip()
        data = {k: v for k, v in (payload.get("values") or {}).items() if k not in virtualmachines.CORE_KEYS}
        data["type"] = str(payload.get("type") or "").strip()
        label = str(payload.get("label") or "").strip()[:200]
        if label:
            data["label"] = label
        role = str(payload.get("role") or "").strip()
        if role:
            data["role"] = role
        if payload.get("commands"):
            data["commands"] = payload["commands"]
        if isinstance(payload.get("shares"), list):
            chosen = sorted({str(x) for x in payload["shares"]})
            known = vm_shares().shares
            unknown = [n for n in chosen if n not in known]
            if unknown:
                return refuse(f"No shared space {', '.join(unknown)}")
            # all of them: none named, so a new one reaches it too
            if set(chosen) != set(known):
                data["shares"] = chosen
        backup_vm = str(payload.get("backup_vm") or "").strip()
        if backup_vm:
            data["backup"] = {"vm": backup_vm, **({"link": str(payload["backup_link"]).strip()}
                                                 if str(payload.get("backup_link") or "").strip() else {})}
        types = vm_types()
        async with vms_lock:
            vms = virtual_machines()
            if original and original not in vms:
                return refuse(f"No virtual machine {original}", status.HTTP_404_NOT_FOUND)
            if name != original and name in vms:
                return refuse(f"A virtual machine named {name} already exists")
            if original and jobs.is_busy(vms[original].key):
                return refuse(f"A job is running on {original}: change it when it ends")
            if data["type"] not in types:
                return refuse(f"No type {data['type'] or '(none)'} of virtual machine is loaded")
            try:
                vm = virtualmachines.parse_machine(name, data, types)
            except ConfigError as exc:
                return refuse(str(exc))
            if vm.error:
                return refuse(vm.error)
            if vm.backup and vm.backup.link and vm.backup.link not in settings.link_targets:
                return refuse(f"No link {vm.backup.link}")
            if vm.backup and not vm.backup.link and vm.backup.vm not in vms and vm.backup.vm != original:
                return refuse(f"The backup {vm.backup.vm} is no virtual machine of this OmniaCLI")
            if vm.backup and not vm.backup.link and vm.backup.vm == original:
                return refuse("A machine cannot be its own backup")
            if original and original != name:
                del vms[original]
                # the machines whose backup it was follow the new name
                for other in vms.values():
                    if other.backup and not other.backup.link and other.backup.vm == original:
                        other.backup.vm = name
                        other.data["backup"] = other.backup.to_dict()
            # its account, when the form gives one: kept with the VMs' passwords
            guest_user = str(payload.get("guest_user") or "").strip()
            guest_password = str(payload.get("guest_password") or "")
            if guest_password and types[vm.type].uses_credentials:
                try:
                    key = await types[vm.type].credentials_key(vm)
                except JobFailed as exc:
                    return refuse(f"The account cannot be saved: {exc}")
                known = vm_passwords()
                known[key] = {"name": name, "user": guest_user or types[vm.type].default_user,
                              "password": guest_password}
                try:
                    await asyncio.to_thread(vbox.save_passwords, settings.vm_passwords_file, known)
                except OSError as exc:
                    return refuse(f"Cannot write {settings.vm_passwords_file}: {exc}", 500)
            vms[name] = vm
            try:
                await asyncio.to_thread(virtualmachines.save, settings.virtual_machines_file, vms, types)
            except OSError as exc:
                return refuse(f"Cannot write {settings.virtual_machines_file}: {exc}", 500)
        return {"ok": True}

    @app.post("/api/virtual-machines/{name}/delete", dependencies=[Depends(admin)])
    async def vm_delete(name: str):
        """The machine taken off OmniaCLI's list: the VM itself is not touched."""
        async with vms_lock:
            vms = virtual_machines()
            vm = vms.get(name)
            if vm is None:
                return refuse(f"No virtual machine {name}", status.HTTP_404_NOT_FOUND)
            if jobs.is_busy(vm.key):
                return refuse(f"A job is running on {name}")
            backing = sorted(o.name for o in vms.values() if o.backup and not o.backup.link and o.backup.vm == name)
            if backing:
                return refuse(f"{name} is the backup of {', '.join(backing)}: change them first")
            del vms[name]
            try:
                await asyncio.to_thread(virtualmachines.save, settings.virtual_machines_file, vms, vm_types())
            except OSError as exc:
                return refuse(f"Cannot write {settings.virtual_machines_file}: {exc}", 500)
        return {"ok": True}

    # what the syncs of the shared spaces know (sharesync.SpaceState)
    share_sync_dir = settings.vm_shares_file.parent / "vm_shares_sync"

    def shares_config() -> "vmshares.Shares":
        """The shares for the rows: a file that cannot be read shows none."""
        try:
            return vmshares.load(settings.vm_shares_file)
        except ConfigError:
            return vmshares.Shares(folder=vmshares.default_folder(settings.vm_shares_file))

    def vm_shares() -> "vmshares.Shares":
        try:
            return vmshares.load(settings.vm_shares_file)
        except ConfigError as exc:
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from None

    def share_row(config: "vmshares.Shares", share: "vmshares.Share", vms: dict) -> dict:
        state = sharesync.SpaceState(share_sync_dir, share.name)
        return {**share.to_dict(), "name": share.name, "links": share.links, "path": str(config.path(share.name)),
                "machines": sorted(n for n, vm in vms.items() if vm.shares is None or share.name in vm.shares),
                # its last sync with each of its links, and the linked OmniaCLIs that synced with it
                "synced": {n: state.link(n).last for n in share.links}, "synced_by": state.by()}

    @app.get("/api/vm-shares", dependencies=[Depends(admin)])
    async def vm_shares_list():
        config, vms = vm_shares(), virtual_machines()
        return {"folder": str(config.folder), "folder_set": config.folder_set,
                "shares": [share_row(config, config.shares[n], vms) for n in sorted(config.shares)]}

    @app.post("/api/vm-shares/save", dependencies=[Depends(admin)])
    async def vm_share_save(payload: dict = Body(...)):
        """A shared space added or changed (original: its name before), or,
        with folder, the folder of the shares' folders."""
        async with vms_lock:
            config, vms = vm_shares(), virtual_machines()
            if "folder" in payload:
                folder = str(payload.get("folder") or "").strip()
                if folder and not os.path.isabs(folder):
                    return refuse("The folder is an absolute path")
                if config.shares and (Path(folder) if folder else vmshares.default_folder(
                        settings.vm_shares_file)) != config.folder:
                    return refuse("The shares' folder changes only while there is no share: "
                                  "their folders would stay behind")
                config.folder_set = folder
                config.folder = Path(folder) if folder else vmshares.default_folder(settings.vm_shares_file)
            else:
                original = str(payload.get("original") or "").strip()
                name = str(payload.get("name") or "").strip()
                try:
                    share = vmshares.parse_share(name, {k: payload.get(k) for k in ("scope", "label", "letter", "links")
                                                        if payload.get(k) not in (None, "")})
                except ConfigError as exc:
                    return refuse(str(exc))
                if original and original not in config.shares:
                    return refuse(f"No shared space {original}", status.HTTP_404_NOT_FOUND)
                if name != original and name in config.shares:
                    return refuse(f"A shared space named {name} already exists")
                missing = [n for n in share.links if n not in settings.link_targets]
                if missing:
                    return refuse(f"No link {', '.join(missing)}")
                if original and original != name:
                    old, new = config.path(original), config.path(name)
                    if new.exists():
                        return refuse(f"{new} exists already: the space cannot take that name")
                    if old.exists():
                        await asyncio.to_thread(old.rename, new)
                    await asyncio.to_thread(sharesync.move_state, share_sync_dir, original, name)
                    del config.shares[original]
                    for vm in vms.values():
                        if vm.shares is not None and original in vm.shares:
                            vm.shares = sorted({*vm.shares, name} - {original})
                elif not original:
                    # a new space reaches every machine, those that name their own too
                    for vm in vms.values():
                        if vm.shares is not None:
                            vm.shares = sorted({*vm.shares, name})
                config.shares[name] = share
                try:
                    vmshares.check_letters(config.shares)
                except ConfigError as exc:
                    return refuse(str(exc))
            try:
                await asyncio.to_thread(vmshares.make_folders, config)
                await asyncio.to_thread(vmshares.save, settings.vm_shares_file, config)
                await asyncio.to_thread(virtualmachines.save, settings.virtual_machines_file, vms, vm_types())
            except OSError as exc:
                return refuse(f"Cannot write the shared spaces: {exc}", 500)
        return {"ok": True}

    @app.post("/api/vm-shares/{name}/delete", dependencies=[Depends(admin)])
    async def vm_share_delete(name: str):
        """A shared space taken off OmniaCLI and its machines (at their next
        start): its folder and its files stay on this computer."""
        async with vms_lock:
            config, vms = vm_shares(), virtual_machines()
            if name not in config.shares:
                return refuse(f"No shared space {name}", status.HTTP_404_NOT_FOUND)
            del config.shares[name]
            for vm in vms.values():
                if vm.shares is not None and name in vm.shares:
                    vm.shares = [n for n in vm.shares if n != name]
            try:
                await asyncio.to_thread(vmshares.save, settings.vm_shares_file, config)
                await asyncio.to_thread(virtualmachines.save, settings.virtual_machines_file, vms, vm_types())
            except OSError as exc:
                return refuse(f"Cannot write the shared spaces: {exc}", 500)
        # what its syncs knew goes: the files stay
        await asyncio.to_thread(sharesync.drop_state, share_sync_dir, name)
        return {"ok": True, "kept": str(config.path(name))}

    # --- the files of a shared space: the file explorer (_files.html) -------

    def share_root(name: str) -> Path:
        config = vm_shares()
        if name not in config.shares:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No shared space {name}")
        root = config.path(name)
        root.mkdir(parents=True, exist_ok=True)
        return root

    def file_refused(exc: "sharefiles.FileRefused"):
        return refuse(str(exc), exc.code)

    @app.get("/vms/shares/{name}", dependencies=[Depends(admin)])
    async def vm_share_page(request: Request, name: str):
        root = share_root(name)
        share = vm_shares().shares[name]
        synced = share.scope == "linked" and bool(share.links)
        return _TEMPLATES.TemplateResponse(request, "vm_share.html", {
            "share": share, "root": str(root), "synced_by": sharesync.SpaceState(share_sync_dir, name).by(),
            "api": f"/api/vm-shares/{quote(name, safe='')}/files",
            "sync": f"/api/vm-shares/{quote(name, safe='')}/sync" if synced else ""})

    @app.get("/api/vm-shares/{name}/files", dependencies=[Depends(admin)])
    async def vm_share_files(name: str, path: str = ""):
        try:
            return {"path": "/".join(sharefiles.parts(path)),
                    "entries": await asyncio.to_thread(sharefiles.list_dir, share_root(name), path)}
        except sharefiles.FileRefused as exc:
            return file_refused(exc)

    @app.get("/api/vm-shares/{name}/files/download")
    async def vm_share_download(request: Request, name: str, path: str, me: Principal = Depends(admin)):
        try:
            target = sharefiles.a_file(share_root(name), path)
        except sharefiles.FileRefused as exc:
            return file_refused(exc)
        who = f" for {me.on_behalf}" if me.on_behalf else ""
        access_log.record("download", me.kind, me.name, request.client.host if request.client else "",
                          f"shared space {name}: {path}{who}")
        return FileResponse(target, media_type="application/octet-stream", filename=target.name)

    @app.get("/api/vm-shares/{name}/files/text", dependencies=[Depends(admin)])
    async def vm_share_text(name: str, path: str):
        try:
            return await asyncio.to_thread(sharefiles.read_text, share_root(name), path)
        except sharefiles.FileRefused as exc:
            return file_refused(exc)

    @app.post("/api/vm-shares/{name}/files/text", dependencies=[Depends(admin)])
    async def vm_share_text_save(name: str, payload: dict = Body(...)):
        if not isinstance(payload.get("text"), str):
            return refuse("No text")
        try:
            await asyncio.to_thread(sharefiles.write_text, share_root(name), str(payload.get("path") or ""),
                                    payload["text"], str(payload.get("encoding") or "utf-8"),
                                    bool(payload.get("crlf")), bool(payload.get("bom")))
        except sharefiles.FileRefused as exc:
            return file_refused(exc)
        except OSError as exc:
            return refuse(f"Cannot write it: {exc.strerror or exc}", 500)
        return {"ok": True}

    @app.post("/api/vm-shares/{name}/files/upload")
    async def vm_share_upload(request: Request, name: str, path: str = "", file: str = Query("", alias="name"),
                              me: Principal = Depends(admin)):
        """A file (the raw body, _upload.html) into a folder of the space; a
        name already there: the file gets name-1.ext."""
        try:
            folder = sharefiles.resolve(share_root(name), path)
            file = sharefiles.check_new_name(file)
        except sharefiles.FileRefused as exc:
            return file_refused(exc)
        if not folder.is_dir():
            return refuse(f"No folder {path or '/'}", status.HTTP_404_NOT_FOUND)
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > vmshares.UPLOAD_MAX:
            return refuse(f"{file}: more than {vmshares.UPLOAD_MAX >> 30} GiB", 413)
        free = shutil.disk_usage(folder).free
        if free - (int(length) if length.isdigit() else 0) < puller.MIN_FREE:
            return refuse(f"{file}: {free >> 20} MiB free here, not enough", status.HTTP_507_INSUFFICIENT_STORAGE)
        try:
            dest = await shell.save_drop(folder, file, request.stream(), limit=vmshares.UPLOAD_MAX)
        except shell.DropRefused as exc:
            return refuse(str(exc), 413)
        except ClientDisconnect:
            return refuse(f"{file}: the upload was interrupted")
        except OSError as exc:
            return refuse(f"{file}: {exc.strerror or exc}", 500)
        who = f" for {me.on_behalf}" if me.on_behalf else ""
        access_log.record("action", me.kind, me.name, request.client.host if request.client else "",
                          f"shared space {name}: {'/'.join([*sharefiles.parts(path), dest.name])} uploaded "
                          f"({dest.stat().st_size} bytes){who}"[:300])
        return {"name": dest.name, "renamed": dest.name != file}

    @app.post("/api/vm-shares/{name}/files/{what}", dependencies=[Depends(admin)])
    async def vm_share_file_action(name: str, what: str, payload: dict = Body(...)):
        """mkdir (name, in folder path), rename (path to name), delete (path),
        resolve (path: a conflict's copy; keep: here or remote)."""
        path, new = str(payload.get("path") or ""), str(payload.get("name") or "")
        actions = {"mkdir": lambda root: sharefiles.make_dir(root, path, new),
                   "rename": lambda root: sharefiles.rename(root, path, new),
                   "delete": lambda root: sharefiles.delete(root, path),
                   # a conflict of a sync decided (sharesync.resolve)
                   "resolve": lambda root: sharesync.resolve(root, path, str(payload.get("keep") or ""))}
        if what not in actions:
            return refuse(f"No action {what}", status.HTTP_404_NOT_FOUND)
        try:
            done = await asyncio.to_thread(actions[what], share_root(name))
        except sharefiles.FileRefused as exc:
            return file_refused(exc)
        except OSError as exc:
            return refuse(f"{path or new}: {exc.strerror or exc}", 500)
        return {"ok": True, "path": done or ""}

    # --- a shared space synced with a linked OmniaCLI (sharesync.py) ---------

    def sync_refused(exc: Exception):
        return refuse(str(exc), exc.code if isinstance(exc, sharefiles.FileRefused) else status.HTTP_409_CONFLICT)

    # what the master calls through its link: the space made, its files
    # listed, a file read or written, the sync's end recorded

    @app.post("/api/vm-shares/{name}/sync/join")
    async def vm_share_join(request: Request, name: str, me: Principal = Depends(admin)):
        """The space made when missing (synced, no letter, every machine),
        for a linked OmniaCLI that syncs with it."""
        async with vms_lock:
            config, vms = vm_shares(), virtual_machines()
            if name in config.shares:
                if config.shares[name].scope != "linked":
                    # its machines' own: never written by another OmniaCLI unasked
                    return refuse(f"its shared space {name} is local (its own machines only): set it synced "
                                  "on that OmniaCLI to sync it", status.HTTP_409_CONFLICT)
                return {"created": False}
            try:
                share = vmshares.parse_share(name, {"scope": "linked"})
            except ConfigError as exc:
                return refuse(str(exc))
            config.shares[name] = share
            for vm in vms.values():
                if vm.shares is not None:
                    vm.shares = sorted({*vm.shares, name})
            try:
                await asyncio.to_thread(vmshares.make_folders, config)
                await asyncio.to_thread(vmshares.save, settings.vm_shares_file, config)
                await asyncio.to_thread(virtualmachines.save, settings.virtual_machines_file, vms, vm_types())
            except OSError as exc:
                return refuse(f"Cannot write the shared spaces: {exc}", 500)
        who = f" for {me.on_behalf}" if me.on_behalf else ""
        access_log.record("action", me.kind, me.name, request.client.host if request.client else "",
                          f"shared space {name} made for a sync{who}")
        return {"created": True}

    @app.get("/api/vm-shares/{name}/sync/manifest", dependencies=[Depends(admin)])
    async def vm_share_manifest(name: str, path: str = "", depth: int = 0):
        root, state = share_root(name), sharesync.SpaceState(share_sync_dir, name)

        def listed():
            cache = state.hashes()
            found = sharesync.manifest(root, cache, path, depth or None)
            cache.save()
            return found
        try:
            return await asyncio.to_thread(listed)
        except sharefiles.FileRefused as exc:
            return file_refused(exc)

    @app.get("/api/vm-shares/{name}/sync/get", dependencies=[Depends(admin)])
    async def vm_share_get(name: str, path: str):
        """A file as a sync takes it: never through a symbolic link."""
        root = share_root(name)
        try:
            names = sharefiles.parts(path)
            folder = sharesync.real_folder(root, "/".join(names[:-1]))
        except sharefiles.FileRefused as exc:
            return file_refused(exc)
        full = folder / names[-1] if folder is not None and names else None
        if full is None or not full.is_file() or full.is_symlink():
            return refuse(f"No file {path}", status.HTTP_404_NOT_FOUND)
        return FileResponse(full, media_type="application/octet-stream")

    @app.post("/api/vm-shares/{name}/sync/put")
    async def vm_share_put(request: Request, name: str, path: str, sha256: str, expect: str = "",
                           mtime: float | None = None, me: Principal = Depends(admin)):
        """A file a sync sends (the raw body): written whole, when its bytes
        give sha256 and the file here is still expect ("" none)."""
        root = share_root(name)
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > vmshares.UPLOAD_MAX:
            return refuse(f"{path}: more than {vmshares.UPLOAD_MAX >> 30} GiB", 413)
        try:
            receiving = await asyncio.to_thread(sharesync.Receiving, root, path, sha256, expect, mtime)
        except sharefiles.FileRefused as exc:
            return file_refused(exc)
        try:
            free = shutil.disk_usage(receiving.dest.parent).free
            if free - (int(length) if length.isdigit() else 0) < puller.MIN_FREE:
                return refuse(f"{path}: {free >> 20} MiB free there, not enough",
                              status.HTTP_507_INSUFFICIENT_STORAGE)
            async for chunk in request.stream():
                if receiving.size + len(chunk) > vmshares.UPLOAD_MAX:
                    return refuse(f"{path}: more than {vmshares.UPLOAD_MAX >> 30} GiB", 413)
                await asyncio.to_thread(receiving.write, chunk)
            await asyncio.to_thread(receiving.finish)
        except (sharesync.SyncSkipped, sharefiles.FileRefused) as exc:
            return sync_refused(exc)
        except ClientDisconnect:
            return refuse(f"{path}: the transfer was interrupted")
        except OSError as exc:
            return refuse(f"{path}: {exc.strerror or exc}", 500)
        finally:
            await asyncio.to_thread(receiving.abort)
        who = f" for {me.on_behalf}" if me.on_behalf else ""
        access_log.record("action", me.kind, me.name, request.client.host if request.client else "",
                          f"shared space {name}: {path} received from a sync ({receiving.size} bytes){who}"[:300])
        return {"ok": True}

    @app.post("/api/vm-shares/{name}/sync/done")
    async def vm_share_sync_done(request: Request, name: str, payload: dict = Body(...),
                                 me: Principal = Depends(admin)):
        """A linked OmniaCLI ended a sync of this space: recorded, its row
        tells it, the access log too."""
        share_root(name)
        counts = {k: int(payload.get(k) or 0) for k in ("sent", "received", "conflicts", "errors")}
        last = {"when": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                "user": me.on_behalf, "under": str(payload.get("under") or ""), **counts}
        await asyncio.to_thread(sharesync.SpaceState(share_sync_dir, name).record_by,
                                me.name if me.kind == "link" else f"{me.kind} {me.name}", last)
        who = f" for {me.on_behalf}" if me.on_behalf else ""
        access_log.record("action", me.kind, me.name, request.client.host if request.client else "",
                          f"shared space {name} synced: {counts['sent']} files sent from here, "
                          f"{counts['received']} received{who}"[:300])
        return {"ok": True}

    # what this OmniaCLI (the master) does

    def sync_links(name: str, link: str = "") -> tuple["vmshares.Share", list[LinkTarget]]:
        share = vm_shares().shares.get(name)
        if share is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No shared space {name}")
        names = [link] if link else share.links
        if share.scope != "linked" or not names or any(n not in share.links for n in names):
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"The shared space {name} is not synced with {link or 'any link'}")
        missing = [n for n in names if n not in settings.link_targets]
        if missing:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"No link {', '.join(missing)}")
        return share, [settings.link_targets[n] for n in names]

    # one sync of a space with a link at a time, whoever starts it (Sync now,
    # a command sent to a backup): each keeps what the files were at its end
    sync_locks: dict[tuple[str, str], asyncio.Lock] = {}

    async def sync_share(job: Job, name: str, link: LinkTarget, user: str, under: str = "") -> "sharesync.Summary":
        lock = sync_locks.setdefault((name, link.name), asyncio.Lock())
        if lock.locked():
            job.log(f"--- the shared space {name} is being synced with {link.name}: waiting for it")
        async with lock:
            try:
                root = share_root(name)
            except HTTPException as exc:
                raise JobFailed(str(exc.detail)) from None
            return await sharesync.sync(job, link_clients.client(link), link, link_headers(link, user, "admin"),
                                        name, root, sharesync.SpaceState(share_sync_dir, name), under)

    def share_sync_job(name: str, link: LinkTarget, source: str, user: str, under: str = "") -> Job:
        """A job: the space (its folder under) synced with the link."""
        share_root(name)

        async def action(job):
            summary = await sync_share(job, name, link, user, under)
            job.result = {**(job.result or {}), "sync": {"link": link.name, "sent": summary.sent,
                                                         "received": summary.received,
                                                         "conflicts": summary.conflicts}}
            job.log(f"--- {summary.text()}")
            if summary.errors:
                raise JobFailed(f"{len(summary.errors)} files not synced: {'; '.join(summary.errors[:3])}"
                                + (" ..." if len(summary.errors) > 3 else ""))
        where = f" ({under})" if under else ""
        return jobs.submit(f"Sync the shared space {name}{where} with {link.name}",
                           [f"share/{name}", f"link/{link.name}/share/{name}"], source, action, kind="share")

    @app.post("/api/vm-shares/{name}/sync")
    async def vm_share_sync(name: str, link: str = "", path: str = "", me: Principal = Depends(admin)):
        """Sync now: the space (its folder path) with its links, or one."""
        try:
            under = "/".join(sharefiles.parts(path))
        except sharefiles.FileRefused as exc:
            return file_refused(exc)
        _, links = sync_links(name, link)
        return {"jobs": [share_sync_job(name, target, f"manual: {me}", me.name, under).id for target in links]}

    @app.get("/api/vm-shares/{name}/sync/status")
    async def vm_share_sync_status(name: str, path: str = "", me: Principal = Depends(admin)):
        """The sync status of the entries of a folder, per link: {links:
        [{name, error, status: {name: status}, only_there: [entry]}]}."""
        share = vm_shares().shares.get(name)
        if share is None:
            return refuse(f"No shared space {name}", status.HTTP_404_NOT_FOUND)
        root, state = share_root(name), sharesync.SpaceState(share_sync_dir, name)
        try:
            under = "/".join(sharefiles.parts(path))
        except sharefiles.FileRefused as exc:
            return file_refused(exc)

        def listed():
            cache = state.hashes()
            found = sharesync.manifest(root, cache, under, 1)
            cache.save()
            return found
        local = await asyncio.to_thread(listed)
        names = share.links if share.scope == "linked" else []

        async def of_link(link_name: str) -> dict:
            out = {"name": link_name, "error": "", "status": {}, "only_there": [],
                   "last": state.link(link_name).last}
            link = settings.link_targets.get(link_name)
            if link is None:
                return {**out, "error": f"no link {link_name}"}
            client, headers = link_clients.client(link), link_headers(link, me.name, "admin")
            try:
                # None: not made there yet, everything goes
                remote = await sharesync.remote_manifest(client, link, headers, name, under, 1,
                                                         timeout=sharesync.STATUS_TIMEOUT, missing_ok=True)
            except JobFailed as exc:
                return {**out, "error": str(exc)}
            return {**out, **sharesync.folder_status(local, remote, state.link(link_name), under)}
        return {"links": list(await asyncio.gather(*(of_link(n) for n in names))),
                "conflict_copy": sharesync.CONFLICT_COPY.pattern}

    def builds_machine(vm: "virtualmachines.VirtualMachine") -> bool:
        """A machine that builds recipes: role build, or named by a recipe's build_on."""
        if vm.role == "build":
            return True
        try:
            defined = builds.load(settings.builds_file)
        except ConfigError:
            return False
        return any(b.recipe is not None and any(not r.link and r.vm == vm.name for r in b.build_on)
                   for b in defined.values())

    def builds_share(job: Job, chosen) -> VmShare:
        """The recipes' folder as a build machine gets it, on builds_letter
        unless a shared space of the machine takes that letter."""
        folder = buildsources.share_dir(settings.builds_dir)
        folder.mkdir(parents=True, exist_ok=True)
        letter = settings.builds_letter
        taken = next((s.name for s in chosen if s.letter == letter), None)
        if taken:
            job.log(f"WARNING: the shared space {taken} takes {letter}:, the letter of the builds' folder: "
                    "recipes cannot run on this machine")
            letter = ""
        return VmShare(buildsources.VBOX_SHARE, str(folder), letter)

    async def start_machine(job: Job, vm: "virtualmachines.VirtualMachine", vm_type) -> None:
        """Start it, its shared spaces attached first when it is stopped."""
        if vm_type.can_share and (await vm_type.state(vm)).state == "stopped":
            config = vm_shares()
            chosen = vmshares.of_machine(vm.shares, config)
            await asyncio.to_thread(vmshares.make_folders, config)
            given = [VmShare(s.name, str(config.path(s.name)), s.letter) for s in chosen]
            if builds_machine(vm):
                given.append(await asyncio.to_thread(builds_share, job, chosen))
            await vm_type.apply_shares(job, vm, given)
        await vm_type.start(job, vm)

    async def restart_machine(job: Job, vm: "virtualmachines.VirtualMachine", vm_type) -> None:
        if (await vm_type.state(vm)).state in ("running", "paused", "starting"):
            await vm_type.shutdown(job, vm, vm_host)
        await start_machine(job, vm, vm_type)

    _VM_ACTIONS = {"start": "Start", "shutdown": "Shut down", "restart": "Restart", "poweroff": "Power off"}

    # the machines OmniaCLI started for a command (their keys), and when each
    # is shut down if no command comes first (kept while OmniaCLI runs: one
    # restarted forgets them, and they stay running)
    started_for_commands: set[str] = set()
    # the build machines running builds hold: machine key -> the build job's id
    build_holding: dict[str, str] = {}
    # the jobs a build's script started on its machine: build job id -> job ids
    build_steps: dict[str, list[str]] = {}
    # a machine held for a build of a linked OmniaCLI (hold route): when a
    # step of it last ran; the hold ends by itself _HOLD_LEASE seconds after
    # (that OmniaCLI stopped, or lost the link, before letting it go)
    hold_seen: dict[str, float] = {}
    # the builds of this OmniaCLI that took a machine of a linked one:
    # build job id -> (the machine, the build, who started it)
    remote_holds: dict[str, tuple["virtualmachines.MachineRef", "builds.Build", str]] = {}

    def expire_holds() -> None:
        """The holds of linked builds whose lease ran out, let go; a hold
        with a step running or waiting keeps its lease."""
        now = time.monotonic()
        for key, seen in list(hold_seen.items()):
            holder = build_holding.get(key)
            if holder is None:
                hold_seen.pop(key, None)
                continue
            if any(jobs.jobs[i].status in (QUEUED, RUNNING) for i in build_steps.get(holder, []) if i in jobs.jobs):
                hold_seen[key] = now
            elif now - seen >= _HOLD_LEASE:
                _logger.warning("the hold of %s by %s ended: no step for %d s", key, holder, _HOLD_LEASE)
                let_go(key, holder)

    def let_go(key: str, holder: str) -> None:
        """A machine held by holder free again: its steps still running
        stopped, its shut down when idle counted from now when OmniaCLI
        started it for commands."""
        if build_holding.get(key) == holder:
            build_holding.pop(key, None)
        hold_seen.pop(key, None)
        for step_id in build_steps.pop(holder, []):
            jobs.stop(step_id, f"the end of the hold of {holder}")
        vm = next((v for v in virtual_machines_or_none().values() if v.key == key), None)
        if vm is not None and key in started_for_commands:
            shut_down_when_idle(vm)

    def virtual_machines_or_none() -> dict:
        try:
            return virtual_machines()
        except HTTPException:
            return {}
    idle_timers: dict[str, tuple[asyncio.Task, float]] = {}

    def cancel_idle(key: str) -> None:
        found = idle_timers.pop(key, None)
        if found:
            found[0].cancel()

    def machine_wanted(keys: list[str], but: Job | None = None) -> bool:
        """A job runs on the machine (its keys: its VM's too, another
        machine may use it), or waits for it."""
        expire_holds()
        return any(k in build_holding for k in keys) or any(
            j is not but and j.status in (QUEUED, RUNNING) and set(keys) & set(j.instances)
            for j in jobs.jobs.values())

    def shut_down_when_idle(vm: "virtualmachines.VirtualMachine") -> None:
        """In _VM_IDLE_SHUTDOWN seconds, the machine shut down: unless a job
        runs on it or waits for it then (the wait starts again)."""
        key, name = vm.key, vm.name
        cancel_idle(key)

        async def later():
            await asyncio.sleep(_VM_IDLE_SHUTDOWN)
            idle_timers.pop(key, None)
            if key not in started_for_commands:
                return
            try:
                now_vm = virtual_machines().get(name)
            except HTTPException:
                now_vm = None
            now_type = vm_types().get(now_vm.type) if now_vm and not now_vm.error else None
            if now_type is None or now_vm.key != key:
                started_for_commands.discard(key)
                return
            keys = machine_keys(now_vm, now_type)
            if machine_wanted(keys):
                # busy (another machine of its VM may be): wait again
                shut_down_when_idle(now_vm)
                return

            async def action(job):
                if machine_wanted(keys, but=job):
                    job.log(f"--- a command for {name} came: it stays running")
                    shut_down_when_idle(now_vm)
                    return
                state = await now_type.state(now_vm)
                if state.state not in ("running", "paused", "starting"):
                    job.log(f"--- {name} is {state.state}: nothing to shut down")
                else:
                    await now_type.shutdown(job, now_vm, vm_host)
                started_for_commands.discard(key)
            jobs.submit(f"Shut down {name}: no command for {_VM_IDLE_SHUTDOWN // 60} minutes",
                        keys, "idle machine", action, kind="machine", machines=[name])
        idle_timers[key] = (asyncio.get_running_loop().create_task(later()), time.time() + _VM_IDLE_SHUTDOWN)

    class _VmHost(VmHost):
        """The account of each machine, in vm_passwords.yaml (0600) with the
        VirtualBox templates' passwords, and its private folder."""

        def credentials(self, key: str) -> dict | None:
            try:
                return vbox.load_passwords(settings.vm_passwords_file).get(key)
            except vbox.VBoxError:
                return None

        @property
        def private_dir(self) -> Path:
            return settings.vm_passwords_file.parent

    vm_host = _VmHost()

    def machine_keys(vm: "virtualmachines.VirtualMachine", vm_type) -> list[str]:
        """The keys a job of the machine holds: its own and its type's."""
        return [vm.key, *vm_type.lock_keys(vm)]

    def local_backup(vm: "virtualmachines.VirtualMachine", command: str, busy_too: bool = True):
        """The backup machine on this OmniaCLI and its type, or why it
        cannot take the command now (busy_too False: being busy is no reason)."""
        found = virtual_machines().get(vm.backup.vm)
        if found is None:
            return f"there is no machine {vm.backup.vm}"
        if found.error:
            return f"{vm.backup} cannot be used: {found.error}"
        found_type = vm_types()[found.type]
        why = found_type.available()
        if why:
            return f"{vm.backup}: {why}"
        if not found_type.can_run_commands:
            return f"{vm.backup}: a machine of type {found.type} runs no commands"
        if command not in found.commands:
            return f"{vm.backup} has no command {command}"
        if busy_too and any(jobs.is_busy(k) for k in machine_keys(found, found_type)):
            return f"{vm.backup} is busy too"
        return found, found_type

    async def backup_free(vm: "virtualmachines.VirtualMachine", command: str, user: str) -> str | None:
        """None when the machine's backup, here or on its linked OmniaCLI, may
        take the command now, else why not."""
        if not vm.backup.link:
            found = local_backup(vm, command)
            return found if isinstance(found, str) else None
        link = settings.link_targets.get(vm.backup.link)
        if link is None:
            return f"there is no link {vm.backup.link}"
        try:
            resp = await link_clients.client(link).get("/api/virtual-machines",
                                                       headers=link_headers(link, user, "admin"))
        except httpx.HTTPError as exc:
            return f"{link.name} does not answer: {describe_error(exc)}"
        if resp.status_code != 200:
            return str(linkcopy.refused(link, resp, "its machines", needs="admin"))
        there = next((m for m in resp.json().get("machines", []) if m.get("name") == vm.backup.vm), None)
        if there is None:
            return f"{link.name} has no machine {vm.backup.vm}"
        if there.get("error"):
            return f"{vm.backup} cannot be used: {there['error']}"
        if command not in {c.get("name") for c in there.get("commands", [])}:
            return f"{vm.backup} has no command {command}"
        if there.get("busy"):
            return f"{vm.backup} is busy too"
        return None

    async def run_on_backup(job: Job, vm: "virtualmachines.VirtualMachine", command: str, user: str,
                            why: str, holds: bool = False) -> None:
        """The command run by the machine's backup: its own definition of the
        command. On this OmniaCLI, in this job: its keys are this job's
        (holds) or taken now, only when free (a job that holds its machine and
        waited for the backup could wait forever on one that does the
        reverse). On a linked OmniaCLI, as a job there (which does not send
        it on to a backup of its own); its log followed into this job, its
        stop asked there when this one stops."""
        if not vm.backup.link:
            found = local_backup(vm, command, busy_too=not holds)
            if isinstance(found, str):
                raise JobFailed(f"{why}, and {found}")
            backup_vm, backup_type = found
            cmd = backup_vm.commands[command]
            job.log(f"--- {why}: its backup {vm.backup} runs {command}")
            taken = []
            if not holds:
                # free a moment ago (local_backup): acquire() on a free lock does not wait
                taken = [jobs.lock(k) for k in sorted(set(machine_keys(backup_vm, backup_type)) - set(job.instances))]
                for lock in taken:
                    await lock.acquire()
                job.instances = sorted({*job.instances, *machine_keys(backup_vm, backup_type)})
            try:
                await run_in_machine(job, backup_vm, backup_type, cmd.script, cmd.args, cmd.timeout)
            finally:
                for lock in reversed(taken):
                    lock.release()
            return
        link = settings.link_targets.get(vm.backup.link)
        if link is None:
            raise JobFailed(f"{why}, and the link {vm.backup.link} of its backup does not exist")
        job.log(f"--- {why}: its backup {vm.backup} runs {command}")
        spaces = backup_spaces(job, vm, link)
        for name in spaces:
            await sync_for_backup(job, name, link, user, "before")
        client, headers = link_clients.client(link), link_headers(link, user, "admin")
        what = f"the command {command} of {vm.backup.vm}"
        try:
            resp = await client.post(f"/api/virtual-machines/{quote(vm.backup.vm, safe='')}/run/"
                                     f"{quote(command, safe='')}", params={"backup": "0"}, headers=headers)
        except httpx.HTTPError as exc:
            raise JobFailed(f"{link.name}: {describe_error(exc)}") from exc
        if resp.status_code != 200:
            raise linkcopy.refused(link, resp, what, needs="admin")
        remote_id = str(resp.json()["job"])
        job.result = {**(job.result or {}), "backup": {"link": link.name, "vm": vm.backup.vm, "job": remote_id}}
        data = await linkcopy.follow_job(job, client, link, headers, remote_id, what, stop_there=True)
        # what it made comes back, failed or not (a build's log is wanted too)
        not_back = []
        for name in spaces:
            try:
                await sync_for_backup(job, name, link, user, "after")
            except JobFailed as exc:
                job.log(f"FAILED: the shared space {name} after the command: {exc}")
                not_back.append(name)
        if data["status"] != "success":
            raise JobFailed(f"{command} on {vm.backup} {data['status']}: {data.get('error') or 'no reason given'}")
        if not_back:
            raise JobFailed(f"{command} ran on {vm.backup}, but the shared space {', '.join(not_back)} "
                            "could not be synced after it: Sync now on its row")

    def backup_spaces(job: Job, vm: "virtualmachines.VirtualMachine", link: LinkTarget) -> list[str]:
        """The synced spaces the machine sees that are synced with the link
        of its backup: synced before and after a command it sends there."""
        try:
            config = vmshares.load(settings.vm_shares_file)
        except ConfigError as exc:
            job.log(f"WARNING: no shared space synced: {exc}")
            return []
        names = []
        for share in vmshares.of_machine(vm.shares, config):
            if share.scope != "linked":
                continue
            if link.name in share.links:
                names.append(share.name)
            else:
                job.log(f"--- the shared space {share.name} is not synced with {link.name}: "
                        f"{vm.backup} does not get its files")
        return names

    async def sync_for_backup(job: Job, name: str, link: LinkTarget, user: str, when: str) -> None:
        """A space synced around a command sent to a backup: a file that
        could not be synced is a warning, a link that does not answer stops
        the job (before: the command is not sent)."""
        job.log(f"--- the shared space {name}: synced with {link.name} {when} the command")
        summary = await sync_share(job, name, link, user)
        job.log(f"--- the shared space {name}: {summary.text()}")
        if summary.errors:
            job.log(f"WARNING: {len(summary.errors)} files of {name} not synced: {'; '.join(summary.errors[:5])}"
                    + (" ..." if len(summary.errors) > 5 else ""))

    async def machine_job(name: str, what: str, source: str, payload: dict | None = None, user: str = "",
                          backup: bool = True, build: str = "") -> Job:
        """A job of a machine, for the page, omniacli machine and the MCP
        tools alike. what: an action of _VM_ACTIONS; "run", the command
        payload["command"]; or "script", payload's script, args, timeout and label
        run once. A command goes to the machine's backup, on this OmniaCLI or
        a linked one (backup False: never, the request of another OmniaCLI's
        job), when the machine cannot be used, when it is busy and its backup
        is free, and when it cannot be started; user: who acts, as a link
        tells there. build: the id of the build job asking, for a step of
        its script: only on the machine it took, which no other job may
        use until it ends."""
        if ":" in name:
            return remote_build_step(name, what, source, payload or {}, build)
        try:
            vm = virtual_machines().get(name)
        except HTTPException as exc:
            raise virtualmachines.MachineRefused(str(exc.detail), exc.status_code) from None
        if vm is None:
            raise virtualmachines.MachineRefused(f"No virtual machine {name}", status.HTTP_404_NOT_FOUND)
        expire_holds()
        holder = build_holding.get(vm.key, "")
        if build and holder != build:
            raise virtualmachines.MachineRefused(f"The build job {build} did not take {name}: "
                                                 "its steps run on the machine it took (OMNIACLI_MACHINE)")
        if holder and holder != build:
            raise virtualmachines.MachineRefused(f"{name} is taken by the build job {holder} until it ends")
        if build:
            # its steps: on its machine, never on a backup
            backup = False
        payload = payload or {}
        command = str(payload.get("command") or "")
        to_backup = backup and what == "run" and vm.backup is not None
        note = ""
        if to_backup:
            vm_type = vm_types().get(vm.type)
            why = vm.error or (vm_type.available() if vm_type else f"no type {vm.type}")
            if not why and vm_type and not vm_type.can_run_commands:
                why = f"a machine of type {vm.type} runs no commands"
            if not why and command in vm.commands:
                busy = [k for k in machine_keys(vm, vm_type) if jobs.is_busy(k)]
                if busy:
                    running = jobs.running_on(busy[0])
                    not_free = await backup_free(vm, command, user)
                    if not_free is None:
                        why = f"{name} is busy" + (f" with the job {running.id}" if running else "")
                    else:
                        note = f"--- {name} is busy, and its backup cannot take it now ({not_free}): waiting here"
            elif not why:
                why = f"{name} has no command {command}"
            if why:
                if vm.backup.link:
                    keys = [f"link/{vm.backup.link}/vm/{vm.backup.vm}"]
                else:
                    found = local_backup(vm, command, busy_too=False)
                    if isinstance(found, str):
                        raise virtualmachines.MachineRefused(f"{why}; its backup: {found}")
                    keys = machine_keys(*found)
                cmd = vm.commands.get(command)
                label = (cmd.label or cmd.name) if cmd else command

                async def on_backup(job):
                    await run_on_backup(job, vm, command, user, why, holds=not vm.backup.link)

                return jobs.submit(f"{label} on {vm.backup} (backup of {name})", keys, source, on_backup,
                                   kind="machine", machines=[name] + ([] if vm.backup.link else [vm.backup.vm]))
        if vm.error:
            raise virtualmachines.MachineRefused(f"{name}: {vm.error}")
        vm_type = vm_types()[vm.type]
        why = vm_type.available()
        if why:
            raise virtualmachines.MachineRefused(f"{name}: {why}")
        payload = payload or {}
        if what in ("run", "script"):
            if not vm_type.can_run_commands:
                raise virtualmachines.MachineRefused(f"A machine of type {vm.type} runs no commands")
            if what == "run":
                cmd = vm.commands.get(str(payload.get("command") or ""))
                if cmd is None:
                    raise virtualmachines.MachineRefused(f"{name} has no command {payload.get('command')}"
                                         + (f" (it has: {', '.join(vm.commands)})" if vm.commands else ""),
                                         status.HTTP_404_NOT_FOUND)
                title = f"{cmd.label or cmd.name} on {name}"
            else:
                try:
                    cmd = virtualmachines.parse_command("once", {"script": payload.get("script"),
                                                                 "args": payload.get("args"),
                                                                 "timeout": payload.get("timeout"),
                                                                 "label": payload.get("label")}, name)
                except ConfigError as exc:
                    raise virtualmachines.MachineRefused(str(exc).replace(", command once", "")) from None
                title = f"{cmd.label or 'Run ' + cmd.script} on {name}"

            async def action(job):
                if note:
                    job.log(note)
                try:
                    await run_in_machine(job, vm, vm_type, cmd.script, cmd.args, cmd.timeout)
                except virtualmachines.StartFailed as exc:
                    if not to_backup:
                        raise
                    job.log(f"FAILED here: {exc}")
                    await run_on_backup(job, vm, cmd.name, user, f"{name} could not take it")
        elif what in _VM_ACTIONS:
            if what == "poweroff" and not vm_type.can_poweroff:
                raise virtualmachines.MachineRefused(f"A machine of type {vm.type} cannot be powered off")
            title = f"{_VM_ACTIONS[what]} {name}"

            async def action(job):
                # a person's choice: no shutdown when idle any more
                cancel_idle(vm.key)
                started_for_commands.discard(vm.key)
                if what == "start":
                    await start_machine(job, vm, vm_type)
                elif what == "restart":
                    await restart_machine(job, vm, vm_type)
                elif what == "shutdown":
                    await vm_type.shutdown(job, vm, vm_host)
                else:
                    await getattr(vm_type, what)(job, vm)
        else:
            raise virtualmachines.MachineRefused(f"No action {what}", status.HTTP_404_NOT_FOUND)
        step = jobs.submit(title, [vm.key, *vm_type.lock_keys(vm)], source, action, kind="machine",
                           machines=[name])
        if build:
            build_steps.setdefault(build, []).append(step.id)
            if vm.key in hold_seen:
                hold_seen[vm.key] = time.monotonic()
        return step

    def remote_build_step(name: str, what: str, source: str, payload: dict, build: str) -> Job:
        """A step of a build of this OmniaCLI on the machine of a linked one
        it took (<link>:<machine>): the shared spaces of its sync sent there,
        the step run there as a job of the machine's hold, its log followed
        here, the spaces brought back (failed or not: its log is wanted too)."""
        held = remote_holds.get(build) if build else None
        if held is None or builds.str_ref(held[0]) != name:
            raise virtualmachines.MachineRefused(
                f"{name}: a machine of a linked OmniaCLI takes only the steps of the build that took it"
                if build or held else f"No virtual machine {name}", status.HTTP_404_NOT_FOUND if not build else 400)
        if what != "script":
            raise virtualmachines.MachineRefused(f"{name}: a build's step on a linked machine is a program "
                                                 "(omniacli machine script)")
        ref, build_def, user = held
        link = settings.link_targets.get(ref.link)
        if link is None:
            raise virtualmachines.MachineRefused(f"{name}: there is no link {ref.link}")
        label = str(payload.get("label") or "").strip() or f"Run {payload.get('script')}"
        body = {k: payload[k] for k in ("script", "args", "timeout", "label") if k in payload}

        async def action(job):
            for space, folder in build_def.sync:
                await sync_build_space(job, space, folder, link, user, "before")
            client, headers = link_clients.client(link), link_headers(link, user, "admin")
            what_there = f"the step on {ref.vm}"
            try:
                resp = await client.post(f"/api/virtual-machines/{quote(ref.vm, safe='')}/script",
                                         json={**body, "hold": build}, headers=headers)
            except httpx.HTTPError as exc:
                raise JobFailed(f"{link.name}: {describe_error(exc)}") from exc
            if resp.status_code != 200:
                raise linkcopy.refused(link, resp, what_there, needs="admin")
            remote_id = str(resp.json()["job"])
            job.result = {**(job.result or {}), "remote": {"link": link.name, "vm": ref.vm, "job": remote_id}}
            data = await linkcopy.follow_job(job, client, link, headers, remote_id, what_there, stop_there=True)
            not_back = []
            for space, folder in build_def.sync:
                try:
                    await sync_build_space(job, space, folder, link, user, "after")
                except JobFailed as exc:
                    job.log(f"FAILED: the shared space {space} after the step: {exc}")
                    not_back.append(space)
            if data["status"] != "success":
                raise JobFailed(f"on {name}: {data['status']}: {data.get('error') or 'no reason given'}")
            if not_back:
                raise JobFailed(f"ran on {name}, but the shared space {', '.join(not_back)} could not be "
                                "synced after it: Sync now on its row")

        step = jobs.submit(f"{label} on {name}", [f"link/{ref.link}/vm/{ref.vm}"], source, action,
                           kind="machine", machines=[name])
        build_steps.setdefault(build, []).append(step.id)
        return step

    async def sync_build_space(job: Job, space: str, folder: str, link: LinkTarget, user: str, when: str) -> None:
        """A space of a build's sync (its folder, "" all of it) synced with the
        link around a step: a file not synced is a warning, a link that does not
        answer stops the step (before: it is not sent)."""
        where = f"{space}/{folder}" if folder else space
        job.log(f"--- the shared space {where}: synced with {link.name} {when} the step")
        summary = await sync_share(job, space, link, user, folder)
        job.log(f"--- the shared space {where}: {summary.text()}")
        if summary.errors:
            job.log(f"WARNING: {len(summary.errors)} files of {where} not synced: {'; '.join(summary.errors[:5])}"
                    + (" ..." if len(summary.errors) > 5 else ""))

    async def machine_route(name: str, what: str, me: Principal, payload: dict | None = None,
                            backup: bool = True):
        build = me.name.removeprefix("build ") if me.kind == "build" else ""
        source = f"build: {build}" if build else f"manual: {me}"
        hold = str((payload or {}).get("hold") or "")
        if hold and me.kind == "link":
            # a step of a linked OmniaCLI's build, on the machine it holds here
            build, source = link_holder(me, hold), f"build of {me}: {hold}"
        try:
            return {"job": (await machine_job(name, what, source, payload, me.name, backup, build)).id}
        except virtualmachines.MachineRefused as exc:
            return refuse(str(exc), exc.code)

    async def run_in_machine(job, vm, vm_type, script: str, args: list[str], timeout: float,
                             env: dict[str, str] | None = None) -> None:
        """A command in the machine: started first when it is stopped. A
        machine started so is shut down when no other command came for
        _VM_IDLE_SHUTDOWN seconds after this one (shut_down_when_idle); one
        that was running is left running."""
        cancel_idle(vm.key)
        now = await vm_type.state(vm)
        if now.state in ("missing", "unknown"):
            raise virtualmachines.StartFailed(f"{vm.name} is {now.state}: {now.detail}")
        # a start that fails leaves the machine running: shut down too
        if now.state == "stopped":
            started_for_commands.add(vm.key)
        try:
            try:
                if now.state == "stopped":
                    job.log(f"--- {vm.name} is stopped: starting it (shut down when no command came for "
                            f"{_VM_IDLE_SHUTDOWN // 60} minutes)")
                    await start_machine(job, vm, vm_type)
                elif not now.ready:
                    job.log(f"--- {vm.name} is {now.state}: waiting until it takes commands")
                    await vm_type.start(job, vm)
            except JobFailed as exc:
                raise virtualmachines.StartFailed(str(exc)) from None
            job.log(f"--- {script} {shlex.join(args)}".rstrip())
            if env:
                job.log("    with " + " ".join(f"{k}={v}" for k, v in sorted(env.items())))
            await vm_type.run_command(job, vm, vm_host, script, args, timeout, **({"env": env} if env else {}))
        finally:
            if vm.key in started_for_commands:
                job.log(f"--- {vm.name} stays running: shut down at "
                        f"{datetime.datetime.fromtimestamp(time.time() + _VM_IDLE_SHUTDOWN):%H:%M} "
                        "if no other command comes")
                shut_down_when_idle(vm)

    # --- builds (builds.py) ------------------------------------------------------

    def defined_builds() -> dict[str, "builds.Build"]:
        try:
            return builds.load(settings.builds_file)
        except ConfigError as exc:
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from None

    async def run_host_program(job: Job, program: "builds.HostProgram", what: str, env: dict) -> None:
        job.log(f"--- {what}")
        cwd = Path(program.cwd) if program.cwd else Path(program.program).parent
        await ops.run(job, [program.program, *program.args], cwd=cwd, timeout=program.timeout, env=env)

    def build_user(job: Job) -> str:
        """Who started the build, as its link requests tell the other side."""
        # a block of a flow: "flow <name>: manual: <user>"
        return job.source.split("manual: ", 1)[1] if "manual: " in job.source else "build"

    async def take_remote_machine(job: Job, build: "builds.Build", ref) -> tuple[str, bool]:
        """A machine of a linked OmniaCLI held for the build (its hold
        route): ("", False) taken; else why not, and whether it is only busy
        (a link that does not answer counts as busy: it may come back)."""
        link = settings.link_targets.get(ref.link)
        if link is None:
            return f"there is no link {ref.link}", False
        if why := link_clients.unreachable(link):
            return f"{link.name} does not answer: {why}", True
        client, headers = link_clients.client(link), link_headers(link, build_user(job), "admin")
        try:
            resp = await client.post(f"/api/virtual-machines/{quote(ref.vm, safe='')}/hold",
                                     json={"hold": job.id}, headers=headers)
        except httpx.HTTPError as exc:
            link_clients.answered(link, exc)
            return f"{link.name} does not answer: {describe_error(exc)}", True
        link_clients.answered(link)
        if resp.status_code == 409:
            return str(resp.json().get("error") or "busy"), True
        if resp.status_code != 200:
            return str(linkcopy.refused(link, resp, f"the machine {ref.vm}", needs="admin")), False
        remote_holds[job.id] = (ref, build, build_user(job))
        job.machines = list(dict.fromkeys([builds.str_ref(ref), *(r.vm for r in build.install_on if not r.link)]))
        job.log(f"--- {builds.str_ref(ref)} builds it")
        return "", False

    async def release_remote_machine(job: Job) -> None:
        """The linked machine the build took let go (a link that does not
        answer: the hold ends there by itself, _HOLD_LEASE after its last step)."""
        held = remote_holds.pop(job.id, None)
        if held is None:
            return
        ref, _, user = held
        for step_id in build_steps.pop(job.id, []):
            if jobs.stop(step_id, f"the build job {job.id}"):
                job.log(f"--- the job {step_id} of the build was still running on {builds.str_ref(ref)}: stopped")
        link = settings.link_targets.get(ref.link)
        if link is None:
            return
        try:
            resp = await link_clients.client(link).post(
                f"/api/virtual-machines/{quote(ref.vm, safe='')}/release", json={"hold": job.id},
                headers=link_headers(link, user, "admin"))
            if resp.status_code != 200:
                job.log(f"WARNING: {builds.str_ref(ref)} not let go ({resp.status_code}): "
                        f"it is free again {_HOLD_LEASE // 60} minutes after the last step")
        except httpx.HTTPError as exc:
            job.log(f"WARNING: {builds.str_ref(ref)} not let go ({describe_error(exc)}): "
                    f"it is free again {_HOLD_LEASE // 60} minutes after the last step")

    async def take_build_machine(job: Job, build: "builds.Build",
                                 wait: bool = True) -> "virtualmachines.VirtualMachine | None":
        """The first machine of build_on that is free, held for the build
        (build_holding here, the hold route on a linked OmniaCLI) until it
        ends: while all are busy, waiting; when none could ever build, the
        job fails. None: a machine of a linked OmniaCLI (remote_holds); with
        wait False (build_on of this OmniaCLI only), none free now."""
        said = ""
        while True:
            vms, types = virtual_machines(), vm_types()
            expire_holds()
            reasons, busy = [], False
            for ref in build.build_on:
                if ref.link:
                    why, was_busy = await take_remote_machine(job, build, ref)
                    if not why:
                        return None
                    reasons.append(f"{ref}: {why}")
                    busy = busy or was_busy
                    continue
                vm = vms.get(ref.vm)
                vm_type = types.get(vm.type) if vm is not None and not vm.error else None
                why = machine_unusable(vm, types)
                if why:
                    reasons.append(f"{ref.vm}: {why}")
                elif vm.key in build_holding:
                    reasons.append(f"{vm.name}: taken by the build job {build_holding[vm.key]}")
                    busy = True
                elif machine_wanted(machine_keys(vm, vm_type)):
                    reasons.append(f"{vm.name}: busy")
                    busy = True
                else:
                    build_holding[vm.key] = job.id
                    cancel_idle(vm.key)
                    # the machines it uses: this one, then those that install
                    job.machines = list(dict.fromkeys([vm.name, *(r.vm for r in build.install_on if not r.link)]))
                    job.log(f"--- {vm.name} builds it")
                    return vm
            if not wait:
                job.log("--- no machine of this OmniaCLI is free now (" + "; ".join(reasons) + ")")
                return None
            if not busy:
                raise JobFailed("no machine of build_on can build it: " + "; ".join(reasons))
            now = "; ".join(reasons)
            if now != said:
                job.log(f"--- waiting for a free build machine ({now})")
                said = now
            await asyncio.sleep(_BUILD_WAIT)

    def release_build_machine(job: Job, vm: "virtualmachines.VirtualMachine") -> None:
        """The machine free again: the jobs the build's script left running
        on it stopped (its script ended or was stopped first), its shut
        down when idle counted from now when it was started for commands."""
        build_holding.pop(vm.key, None)
        for step_id in build_steps.pop(job.id, []):
            if jobs.stop(step_id, f"the build job {job.id}"):
                job.log(f"--- the job {step_id} of the build was still running on {vm.name}: stopped")
        if vm.key in started_for_commands:
            shut_down_when_idle(vm)

    async def run_build(job: Job, build: "builds.Build") -> None:
        """The build: before_build here, a free build machine taken, the
        build script run here with what it needs to send its steps there
        (OMNIACLI_URL, OMNIACLI_TOKEN of this build only, OMNIACLI_MACHINE,
        OMNIACLI_BUILD), the machine let go, after_build here."""
        if build.script is None:
            raise JobFailed(f"the build {build.name} is made by a recipe: run_recipe runs it")
        before = await asyncio.to_thread(output_files, build)
        token = secrets.token_urlsafe(32)
        env = ops.child_env({"OMNIACLI_URL": self_url, "OMNIACLI_TOKEN": token, "OMNIACLI_BUILD": job.id})
        env.pop("OMNIACLI_TOKEN_FILE", None)
        if "before_build" in build.host_actions:
            await run_host_program(job, build.host_actions["before_build"], "before_build", env)
        for problem in sync_problems(build):
            job.log(f"WARNING: {problem}")
        vm = await take_build_machine(job, build)
        name = vm.name if vm is not None else builds.str_ref(remote_holds[job.id][0])
        build_tokens[token] = job.id
        job.result = {**(job.result or {}), "machine": name}
        try:
            await run_host_program(job, build.script, f"the build on {name}", {**env, "OMNIACLI_MACHINE": name})
        finally:
            build_tokens.pop(token, None)
            if vm is not None:
                release_build_machine(job, vm)
            else:
                await release_remote_machine(job)
        if "after_build" in build.host_actions:
            await run_host_program(job, build.host_actions["after_build"], "after_build", env)
        if build.install_on:
            after = await asyncio.to_thread(output_files, build)
            made = sorted(name for name, seen in after.items() if before.get(name) != seen)
            await install_build(job, build, made)

    history_lock = asyncio.Lock()

    async def run_recipe(job: Job, build: "builds.Build", kind: str, version: str | None = None,
                         tag: str | None = None, commits: dict[str, dict] | None = None,
                         flow: dict | None = None) -> None:
        """A build made by a recipe (buildsources.py), with its version
        (buildhistory.py: the next one of the recipe, or the one its link
        gave) and its line in the recipe's history, kept to its end; tag:
        the tag its link puts on what it builds. A test or an install
        recipe carries the version of the build it takes (its inputs,
        resolved first) and builds from the commits that build was made
        from (commits: the ones its link chose). flow: a block of a run of a
        flow (flows.py), {commits: by repository_key, versions: {recipe:
        version}}: its repositories at the commits the run took, its inputs
        the builds the run made."""
        recipe = build.recipe
        resolved = pinned = None
        fixed = (flow or {}).get("versions") or {}
        if not build.kept_by and (recipe.type != "build" or flow):
            resolved = await asyncio.to_thread(buildinputs.resolve, settings.builds_dir, recipe, kind, fixed)
        if recipe.type != "build" and not build.kept_by:
            tested = next((g for g in resolved if g["name"] == recipe.tested_input()), None)
            version = tested["version"] if tested else ""
            recipes = {n: b.recipe for n, b in defined_builds().items() if b.recipe is not None}
            pinned = buildinputs.pinned_commits(recipe, resolved, recipes)
        elif build.kept_by and commits:
            pinned = commits
        elif recipe.type != "build":
            pinned = {}
        if flow and not build.kept_by:
            pinned = {**(pinned or {}), **buildsources.flow_pins(recipe, flow.get("commits") or {})}
        async with history_lock:
            try:
                version = await asyncio.to_thread(buildhistory.start, settings.builds_dir, build.name, job.id,
                                                  kind, version, build.kept_by, recipe.first_number, recipe.type)
            except ValueError as exc:
                raise JobFailed(str(exc)) from None
        if recipe.type == "build":
            job.log(f"--- version {version} ({buildhistory.ENV})")
        else:
            job.log(f"--- {recipe.type} of " + (f"version {version} ({buildhistory.ENV})" if version
                                                 else "the sources (no build taken: no version)"))
        job.result = {**(job.result or {}), "version": version, "kind": kind, "type": recipe.type}
        status, error, files = "failed", None, []
        try:
            files = await build_recipe(job, build, kind, version, tag, resolved, pinned)
            status = "success"
        except asyncio.CancelledError:
            status = "stopped"
            raise
        except Exception as exc:
            error = str(exc)
            raise
        finally:
            if (job.result or {}).get("progress"):
                buildhistory.close(job.result["progress"])
            async with history_lock:
                await asyncio.to_thread(buildhistory.finish, settings.builds_dir, build.name, version, status,
                                        job.result, error, files, job.id)

    async def build_recipe(job: Job, build: "builds.Build", kind: str, version: str,
                           tag: str | None = None, resolved: list[dict] | None = None,
                           pinned: dict[str, dict] | None = None) -> list[Path]:
        """before_build here; a build machine of build_on: one of this
        OmniaCLI free now (build_recipe_here), else the recipe built by the
        linked OmniaCLI of the first <link>:<machine> (build_recipe_there;
        with machines of this OmniaCLI only, waiting for one); the results
        kept and published; after_build here; the published results
        installed; at last the commits built tagged (tag, else
        <stage>_<product>_<version>) by the OmniaCLI that fetched them. The
        results made. A test or an install (recipe.type) tags nothing and
        may make no result; resolved: its inputs, already resolved;
        pinned: the commits its repositories take."""
        recipe = build.recipe
        builds_it = recipe.type == "build"
        tag = (tag or buildsources.tag_name(kind, recipe.product or build.name, version)) if builds_it else None
        local = [r for r in build.build_on if not r.link]
        remote = [r for r in build.build_on if r.link]
        env = ops.child_env({"OMNIACLI_BUILD": job.id, buildhistory.ENV: version})
        # where this kind uploads, checked before anything is built
        upload_to = None
        if recipe.upload.get(kind):
            try:
                found = await asyncio.to_thread(uploads.load, settings.uploads_file)
                upload_to = uploads.resolve(found, recipe.upload[kind])
            except uploads.UploadError as exc:
                raise JobFailed(f"the upload of a {kind} build: {exc}") from None
        # the builds of other recipes it takes, checked before anything is built
        if resolved is None:
            resolved = await asyncio.to_thread(buildinputs.resolve, settings.builds_dir, recipe, kind)
        if resolved:
            job.result = {**(job.result or {}), "inputs": resolved}
            for given in resolved:
                job.log(f"--- input {given['name']}: {given['recipe']} {given['version']} ({given['kind']}): "
                        + ", ".join(f["name"] for f in given["files"]))
        if "before_build" in build.host_actions:
            await run_host_program(job, build.host_actions["before_build"], "before_build", env)
        job.log(f"--- {kind} build")
        vm = await take_build_machine(job, dataclasses.replace(build, build_on=local), wait=not remote) \
            if local else None
        progress = await build_progress(job, build, vm.name if vm is not None else builds.str_ref(remote[0]),
                                        "" if vm is not None else remote[0].link, recipe.upload.get(kind, ""))
        if vm is not None:
            try:
                if not build.kept_by:
                    # a linked OmniaCLI's recipe has its inputs from it (build_input_file)
                    if resolved:
                        buildhistory.enter(progress, "inputs")
                    await asyncio.to_thread(buildinputs.copy_in, settings.builds_dir, build.name, resolved)
                await build_recipe_here(job, build, vm, kind, version, progress, pinned)
            finally:
                release_build_machine(job, vm)
        else:
            await build_recipe_there(job, build, remote[0], kind, version, progress, tag, resolved, pinned)
        if recipe.publish:
            buildhistory.enter(progress, "publish")
        output = buildsources.work_dir(settings.builds_dir, build.name) / "output"
        made = await asyncio.to_thread(buildsources.results, settings.builds_dir, build.name, recipe.results)
        if not made and builds_it:
            raise JobFailed(f"the build made no result ({recipe.results}) in {output}")
        job.log("--- results: " + (", ".join(p.name for p in made) or "none"))
        job.result = {**(job.result or {}), "results": [p.name for p in made]}
        copied: list[Path] = []
        if recipe.publish:
            names = [recipe.published_name(kind, version, p.name) for p in made]
            copied = await asyncio.to_thread(buildsources.publish, made, Path(recipe.publish), names)
            job.log(f"--- published in {recipe.publish}: "
                    + ", ".join(n if n == p.name else f"{p.name} as {n}" for p, n in zip(made, names)))
            job.result["published"] = [str(p) for p in copied]
        if upload_to is not None:
            buildhistory.enter(progress, "upload")
            dest, channel = upload_to
            job.result["uploaded"] = []
            for path in copied:
                job.result["uploaded"].append(await uploads.upload(job, settings.uploads_file, dest, channel,
                                                                   path, path.name))
        if "after_build" in build.host_actions:
            await run_host_program(job, build.host_actions["after_build"], "after_build", env)
        if build.install_on:
            buildhistory.enter(progress, "install")
            # the machines install from publish: the names there
            installers = [p.name for p in copied if fnmatch.fnmatchcase(p.name, build.install.installers)]
            await install_build(job, build, installers)
        if vm is not None and builds_it:
            # the sources were fetched here: tagged here (a link's build
            # tagged them there, before its results came)
            job.log(f"--- the commits built tagged {tag}")
            try:
                options = await asyncio.to_thread(gitcredentials.builds_options, settings.credentials_file)
            except gitcredentials.CredentialError as exc:
                raise JobFailed(f"the builds' git credentials: {exc}") from None
            await buildsources.tag_sources(job, settings.builds_dir, recipe, job.result.get("sources") or {}, tag,
                                           options)
            job.result["tagged"] = tag
        buildhistory.close(progress)
        return made

    async def build_progress(job: Job, build: "builds.Build", machine: str, remote: str, upload: str = "") -> dict:
        """The progress of the build on machine (remote: the link that builds
        it), each phase expecting its time from the recipe's history there."""
        entries = await asyncio.to_thread(buildhistory.load, settings.builds_dir, build.name)
        expect = buildhistory.expected(entries, machine)
        phases = buildhistory.recipe_phases(build.recipe, remote, install=bool(build.install_on), upload=upload)
        progress = job.result["progress"] = buildhistory.plan(phases, expect)
        found = buildhistory.estimate(progress, 0)
        job.log(f"--- expected on {machine}: about {round(found[1] / 60)} min (the last successful builds there)"
                if found else f"--- no successful build on {machine} yet: no time expected")
        return progress

    async def build_recipe_here(job: Job, build: "builds.Build", vm: "virtualmachines.VirtualMachine",
                                kind: str, version: str, progress: dict,
                                pinned: dict[str, dict] | None = None) -> None:
        """The recipe built on vm, a machine of this OmniaCLI held for it: the
        sources fetched and exported, work and output emptied; in the
        machine the recipe's folder checked, the virtualenv made and
        filled, the steps run in order, with the version in their
        environment (buildhistory.ENV, over a variable of the recipe's env)."""
        recipe = build.recipe
        job.result = {**(job.result or {}), "machine": vm.name}
        buildhistory.enter(progress, "sources")
        await build_sources(job, build, kind, pinned)
        await asyncio.to_thread(buildsources.clean_folders, settings.builds_dir, build.name)
        missing = [t for t in recipe.tools if not (buildsources.tools_dir(settings.builds_dir) / t).exists()]
        if missing:
            raise JobFailed(f"no tool {', '.join(missing)} in {buildsources.tools_dir(settings.builds_dir)}")
        vm_type = vm_types()[vm.type]
        if vm.type != "vbox_windows":
            raise JobFailed(f"{vm.name} is a {vm.type} machine: a recipe runs on Windows machines "
                            "(vbox_windows) for now")
        where = buildsources.places(build.name, settings.builds_letter)
        cmd = "C:\\Windows\\System32\\cmd.exe"
        # the folder of the builds must be there: a machine that was
        # running before it was attached gets it at its next start
        buildhistory.enter(progress, "machine")
        job.log(f"--- {vm.name} sees the build's folder on {settings.builds_letter}:")
        try:
            await run_in_machine(job, vm, vm_type, cmd, ["/c", "dir", "/b", where["sources"]], 120)
        except JobFailed:
            raise JobFailed(f"{vm.name} does not see {where['sources']}: the builds' folder reaches a machine "
                            f"when OmniaCLI starts it (shut {vm.name} down, then run the build again)") from None
        if recipe.venv is not None:
            buildhistory.enter(progress, "venv")
            venv = buildsources.venv_dir(build.name)
            job.log(f"--- the virtualenv {venv}")
            await run_in_machine(job, vm, vm_type, recipe.venv.python, ["-m", "venv", venv], 1800)
            for req in recipe.venv.requirements:
                await run_in_machine(job, vm, vm_type, where["python"],
                                     ["-m", "pip", "install", "--disable-pip-version-check", "-r",
                                      f"{where['sources']}\\{buildsources.in_machine(req)}"], 3600)
        for n, step in enumerate(recipe.steps, 1):
            buildhistory.enter(progress, f"step{n}")
            job.log(f"--- step {n}" + (f": {step.label}" if step.label else "")
                    + (" (in the desktop session)" if n in recipe.desktop_steps else ""))
            step_env = {**{k: builds.fill(v, where) for k, v in recipe.env.items()}, buildhistory.ENV: version}
            if n in recipe.desktop_steps:
                await run_desktop_step(job, build, vm, vm_type, n, step, where, step_env)
                continue
            await run_in_machine(job, vm, vm_type, builds.fill(step.script, where),
                                 [builds.fill(a, where) for a in step.args], step.timeout, step_env)

    async def run_desktop_step(job: Job, build: "builds.Build", vm: "virtualmachines.VirtualMachine", vm_type,
                               n: int, step, where: dict[str, str], env: dict[str, str]) -> None:
        """Step n of the recipe in the machine's desktop session (desktopstep.py):
        its files written in the build's work folder, the account logged in
        on the desktop when it is not, the task run and waited for in the
        machine, its log followed here; the task ended and the windows the
        watcher read reported, whatever happened."""
        if not hasattr(vm_type, "desktop_login"):
            raise JobFailed(f"{vm.name} is a {vm.type} machine: a step in the desktop session needs a Windows "
                            "VirtualBox machine (vbox_windows)")
        host_dir = buildsources.work_dir(settings.builds_dir, build.name) / "work" / ".desktop"
        host_dir.mkdir(parents=True, exist_ok=True)
        share = vmshares.VBOX_PREFIX + buildsources.VBOX_SHARE
        files = {"console.bat": desktopstep.console_bat(), "battery.ps1": desktopstep.BATTERY_PS1,
                 "watch.ps1": desktopstep.WATCH_PS1,
                 f"step{n}.bat": desktopstep.step_bat(n, where, share, settings.builds_letter,
                                                      builds.fill(step.script, where),
                                                      [builds.fill(a, where) for a in step.args], env),
                 f"run{n}.bat": desktopstep.run_bat(n, where, share, build.name),
                 f"end{n}.bat": desktopstep.end_bat(n, build.name)}
        for name, data in files.items():
            (host_dir / name).write_bytes(data)
        for name in (f"step{n}.log", f"step{n}.status", f"step{n}.stop", f"watch{n}.log"):
            (host_dir / name).unlink(missing_ok=True)
        cmd, here = "C:\\Windows\\System32\\cmd.exe", desktopstep.folder(where)

        async def logged_in() -> bool:
            try:
                await run_in_machine(job, vm, vm_type, cmd, ["/c", f"{here}\\console.bat"], 60)
                return True
            except JobFailed:
                return False

        if not await logged_in():
            await vm_type.desktop_login(job, vm, vm_host)
            for _ in range(24):
                await asyncio.sleep(5)
                if await logged_in():
                    break
            else:
                raise JobFailed(f"{vm.name}: its account did not log in on the desktop within 2 minutes")
            job.log("--- logged in: 20 s for the desktop and its shared folders")
            await asyncio.sleep(20)
        log_file = host_dir / f"step{n}.log"
        done = asyncio.Event()

        async def follow() -> None:
            # the step's output, line by line, as the task writes it
            offset, rest = 0, b""
            while True:
                finished = done.is_set()
                try:
                    with open(log_file, "rb") as fh:
                        fh.seek(offset)
                        data = fh.read()
                    offset += len(data)
                except FileNotFoundError:
                    data = b""
                rest += data
                *lines, rest = rest.split(b"\n")
                for line in lines:
                    job.log("  " + desktopstep.decode(line).rstrip("\r"))
                if finished:
                    if rest.strip():
                        job.log("  " + desktopstep.decode(rest).rstrip("\r"))
                    return
                await asyncio.sleep(2)

        follower = asyncio.create_task(follow())
        try:
            await run_in_machine(job, vm, vm_type, cmd, ["/c", f"{here}\\run{n}.bat"], step.timeout)
        finally:
            done.set()
            with contextlib.suppress(Exception):
                await follower
            try:
                await run_in_machine(job, vm, vm_type, cmd, ["/c", f"{here}\\end{n}.bat"], 120)
            except Exception as exc:  # the step's own outcome matters more
                job.log(f"WARNING: the task of step {n} could not be ended: {exc}")
            watched = host_dir / f"watch{n}.log"
            read = [desktopstep.decode(line).strip() for line in
                    (watched.read_bytes().splitlines() if watched.is_file() else [])]
            read = [line for line in read if line]
            for line in read:
                job.log(f"--- window (step {n}): {line}")
            if read:
                job.result = {**(job.result or {}),
                              "windows": [*(job.result or {}).get("windows", []), *[f"step {n}: {r}" for r in read]]}

    async def build_recipe_there(job: Job, build: "builds.Build", ref, kind: str, version: str,
                                 progress: dict, tag: str | None, resolved: list[dict] | None = None,
                                 pinned: dict[str, dict] | None = None) -> None:
        """The recipe built by the linked OmniaCLI of ref on its machine: the
        recipe (and the credentials that changed) sent first, the build
        run there as its job with this build's version, followed here line by line (stopped there
        when stopped here), its results downloaded into this build's output."""
        link = settings.link_targets.get(ref.link)
        if link is None:
            raise JobFailed(f"there is no link {ref.link}")
        user = build_user(job)
        job.log(f"--- {builds.str_ref(ref)} builds it: the recipe sent to {link.name}")
        for note in await sync_recipe(build, user, links=[ref.link], strict=True):
            job.log(note)
        client, headers = link_clients.client(link), link_headers(link, user, "admin")
        name = quote(build.name, safe="")
        if resolved:
            buildhistory.enter(progress, "inputs")
            await send_inputs(job, client, link, headers, build.name, resolved)
        try:
            run = {"kind": kind, "version": version, **({"tag": tag} if tag is not None else {}),
                   **({"commits": pinned} if pinned else {})}
            resp = await client.post(f"/api/builds/{name}/run", json=run, headers=headers)
        except httpx.HTTPError as exc:
            raise JobFailed(f"{link.name}: {describe_error(exc)}") from exc
        if resp.status_code != 200:
            raise linkcopy.refused(link, resp, f"the build {build.name}", needs="admin")
        remote_id = str(resp.json()["job"])
        job.result = {**(job.result or {}), "machine": builds.str_ref(ref),
                      "remote": {"link": link.name, "job": remote_id}}
        phases = {s["id"] for s in progress["steps"]}

        def follow(state: dict) -> None:
            # the phase the job there is in, as this job's
            there_now = ((state.get("result") or {}).get("progress") or {}).get("step")
            if there_now in phases and there_now != progress.get("step"):
                buildhistory.enter(progress, there_now)

        data = await linkcopy.follow_job(job, client, link, headers, remote_id, "the build", stop_there=True,
                                         on_state=follow)
        there = data.get("result") or {}
        if there.get("sources"):
            job.result["sources"] = there["sources"]
        if data["status"] != "success":
            raise JobFailed(f"on {builds.str_ref(ref)}: {data['status']}: {data.get('error') or 'no reason given'}")
        if there.get("version") != version:
            # an OmniaCLI before the versions ignores the one sent
            raise JobFailed(f"{link.name} built it without the version {version}: update OmniaCLI there")
        if there.get("kind") != kind:
            # an OmniaCLI before the kinds of build ignores the one sent
            raise JobFailed(f"{link.name} did not make a {kind} build: update OmniaCLI there")
        if tag is not None:
            if there.get("tagged") != tag:
                # an OmniaCLI before the tags ignores the one sent
                raise JobFailed(f"{link.name} did not tag the commits it built {tag}: update OmniaCLI there")
            job.result["tagged"] = tag
        elif there.get("type") != build.recipe.type:
            # an OmniaCLI before the types of recipe built it as a build
            raise JobFailed(f"{link.name} did not run it as a {build.recipe.type}: update OmniaCLI there")
        buildhistory.enter(progress, "download")
        output = (await asyncio.to_thread(buildsources.clean_folders, settings.builds_dir, build.name)) / "output"
        for file in there.get("results") or []:
            await download_result(job, client, link, headers, build.name, str(file), output)

    async def send_inputs(job: Job, client, link, headers: dict, build: str, resolved: list[dict]) -> None:
        """The inputs of the build to the linked OmniaCLI that builds it:
        its inputs folder emptied there, then each file sent with its
        sha256, which it checks."""
        name = quote(build, safe="")
        try:
            resp = await client.post(f"/api/builds/{name}/inputs/clear", headers=headers)
            if resp.status_code == 404 and "No build" not in resp.text:
                raise JobFailed(f"{link.name} takes no inputs of a build: update OmniaCLI there")
            if resp.status_code != 200:
                raise linkcopy.refused(link, resp, f"the inputs of {build}", needs="admin")
            for given in resolved:
                for file in given["files"]:
                    job.log(f"--- input {given['name']}: {file['name']} to {link.name} ({file['size'] >> 10} KiB)")

                    async def chunks(path=file["path"]):
                        with open(path, "rb") as fh:
                            while block := await asyncio.to_thread(fh.read, 1 << 20):
                                yield block

                    resp = await client.post(
                        f"/api/builds/{name}/inputs/{quote(given['name'], safe='')}/{quote(file['name'], safe='')}",
                        params={"sha256": file["sha256"]}, content=chunks(),
                        headers={**headers, "Content-Type": "application/octet-stream"})
                    if resp.status_code != 200:
                        raise linkcopy.refused(link, resp, f"the input {given['name']}/{file['name']}", needs="admin")
        except httpx.HTTPError as exc:
            raise JobFailed(f"{link.name}: {describe_error(exc)} while sending the inputs") from exc

    async def download_result(job: Job, client, link, headers: dict, build: str, file: str, output: Path) -> None:
        """A result of the build there into output, through a .part file."""
        if "/" in file or "\\" in file or file.startswith("."):
            raise JobFailed(f"{link.name} names a result {file!r}: not a file name")
        part = output / f".{file}.part"
        job.log(f"--- {file} from {link.name}")
        size = 0
        try:
            async with client.stream("GET", f"/api/builds/{quote(build, safe='')}/results/{quote(file, safe='')}",
                                     headers=headers) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    raise linkcopy.refused(link, resp, f"the result {file}", needs="admin")
                with open(part, "wb") as fh:
                    async for chunk in resp.aiter_bytes(1 << 20):
                        fh.write(chunk)
                        size += len(chunk)
            part.replace(output / file)
        except httpx.HTTPError as exc:
            raise JobFailed(f"{link.name}: {describe_error(exc)} while downloading {file}") from exc
        finally:
            part.unlink(missing_ok=True)
        job.log(f"{size >> 10} KiB")

    # --- recipes sent to linked OmniaCLIs (buildlinks.py) ----------------------

    builds_links_lock = asyncio.Lock()

    def builds_links_file() -> Path:
        return settings.builds_file.parent / "builds_links.yaml"

    def builds_credentials_here() -> dict:
        try:
            return gitcredentials.load(settings.credentials_file).get(gitcredentials.BUILDS_SCOPE, {})
        except gitcredentials.CredentialError:
            return {}

    def credentials_to_send(build: "builds.Build") -> list[dict]:
        """The hosts of a recipe that have a builds' credential here never sent
        to a link of its build_on: each waits for an admin's Send."""
        links = sorted({r.link for r in build.build_on if r.link})
        if build.recipe is None or not links:
            return []
        creds, sent = builds_credentials_here(), buildlinks.load(builds_links_file())
        return [{"link": lk, "host": h} for lk in links for h in builds.hosts(build)
                if h in creds and h not in sent.get(lk, {})]

    async def send_credential(link, host: str, cred, user: str) -> None:
        """One builds' credential of this OmniaCLI to the builds' credentials
        of link, and what was sent noted (buildlinks)."""
        client, headers = link_clients.client(link), link_headers(link, user, "admin")
        try:
            resp = await client.post("/api/credentials/save", headers=headers, json={
                "kind": "builds", "name": gitcredentials.BUILDS_SCOPE.split(":", 1)[1], "host": host,
                "username": cred.username, "token": cred.token})
        except httpx.HTTPError as exc:
            raise JobFailed(f"{link.name}: {describe_error(exc)}") from exc
        if resp.status_code != 200:
            raise linkcopy.refused(link, resp, f"the builds' credential of {host}", needs="admin")
        async with builds_links_lock:
            sent = buildlinks.load(builds_links_file())
            sent.setdefault(link.name, {})[host] = buildlinks.digest(cred.username, cred.token)
            await asyncio.to_thread(buildlinks.save, builds_links_file(), sent)

    async def sync_recipe(build: "builds.Build", user: str, links: list[str] | None = None,
                          strict: bool = False) -> list[str]:
        """The recipe sent to each link of its build_on (links: only these),
        for the machine named there, and the credentials of its hosts already
        sent once whose user or token changed here sent again. What happened,
        as lines for a log; with strict, a link that fails fails (JobFailed),
        else it is a line too."""
        notes: list[str] = []
        if build.recipe is None:
            return notes
        refs = {}
        for ref in build.build_on:
            if ref.link and (links is None or ref.link in links):
                refs.setdefault(ref.link, ref)
        creds = builds_credentials_here()
        for name, ref in sorted(refs.items()):
            link = settings.link_targets.get(name)
            try:
                if link is None:
                    raise JobFailed(f"there is no link {name}")
                client, headers = link_clients.client(link), link_headers(link, user, "admin")
                try:
                    resp = await client.post(f"/api/builds/{quote(build.name, safe='')}/linked", headers=headers,
                                             json=builds.linked_recipe(build, ref.vm))
                except httpx.HTTPError as exc:
                    raise JobFailed(f"{name}: {describe_error(exc)}") from exc
                if resp.status_code != 200:
                    raise linkcopy.refused(link, resp, f"the recipe {build.name}", needs="admin")
                if resp.json().get("changed"):
                    notes.append(f"--- the recipe {build.name} sent to {name} (changed there)")
                sent = buildlinks.load(builds_links_file()).get(name, {})
                for host in builds.hosts(build):
                    cred = creds.get(host)
                    if cred is None or host not in sent:
                        continue
                    if sent[host] != buildlinks.digest(cred.username, cred.token):
                        await send_credential(link, host, cred, user)
                        notes.append(f"--- the builds' credential of {host} changed here: sent again to {name}")
            except JobFailed as exc:
                if strict:
                    raise
                notes.append(f"WARNING: {exc}")
        return notes

    def output_files(build: "builds.Build") -> dict[str, tuple[int, int]]:
        """The installers in the build's output now: name -> (size, mtime)."""
        folder = Path(build.output) if build.output else None
        if folder is None or build.install is None or not folder.is_dir():
            return {}
        found = {}
        for entry in folder.iterdir():
            if entry.is_file() and fnmatch.fnmatchcase(entry.name, build.install.installers):
                st = entry.stat()
                found[entry.name] = (st.st_size, st.st_mtime_ns)
        return found

    async def install_build(job: Job, build: "builds.Build", installers: list[str]) -> None:
        """What the build made installed on each machine of install_on, each
        as a job of that machine (started when stopped, waited for when
        busy), all at once; the build fails when one did not install."""
        if not installers:
            raise JobFailed(f"the build wrote no installer ({build.install.installers}) in {build.output}: "
                            "nothing to install")
        job.log(f"--- installing {', '.join(installers)} on "
                + ", ".join(builds.str_ref(r) for r in build.install_on))
        vms, types = virtual_machines(), vm_types()
        # in the order of install_on
        results: dict[str, str] = {builds.str_ref(r): "" for r in build.install_on}
        started: dict[str, Job] = {}
        for ref in build.install_on:
            label = builds.str_ref(ref)
            if ref.link:
                results[label] = "not run: a machine of a linked OmniaCLI does not install yet"
                continue
            vm = vms.get(ref.vm)
            vm_type = types.get(vm.type) if vm is not None and not vm.error else None
            why = ("no such machine" if vm is None else vm.error or
                   (f"no type {vm.type}" if vm_type is None else vm_type.available() or
                    ("" if vm_type.can_run_commands else f"a machine of type {vm.type} runs no commands")))
            if not why and vm.key in build_holding:
                why = f"taken by the build job {build_holding[vm.key]}"
            if why:
                results[label] = f"not run: {why}"
                continue

            async def install(install_job: Job, vm=vm, vm_type=vm_type) -> None:
                await install_on_machine(install_job, build, vm, vm_type, installers)

            started[label] = jobs.submit(f"Install {build.label or build.name} on {vm.name}",
                                         machine_keys(vm, vm_type), f"build: {job.id}", install,
                                         kind="install", machines=[vm.name])
            job.log(f"--- {label}: the job {started[label].id}")
        try:
            while any(not j.finished_flag for j in started.values()):
                await asyncio.sleep(_INSTALL_POLL)
        except asyncio.CancelledError:
            for j in started.values():
                jobs.stop(j.id, f"the build job {job.id}")
            raise
        for label, j in started.items():
            results[label] = "ok" if j.status == SUCCESS else f"{j.status}: {j.error or 'no reason given'}"
        job.result = {**(job.result or {}), "installers": installers, "installs": results}
        for label, result in results.items():
            job.log(f"--- {label}: " + ("OK" if result == "ok" else f"FAIL {result}"))
        failed = [label for label, result in results.items() if result != "ok"]
        if failed:
            raise JobFailed(f"built, but not installed on {', '.join(failed)}")

    async def install_on_machine(job: Job, build: "builds.Build", vm: "virtualmachines.VirtualMachine",
                                 vm_type, installers: list[str]) -> None:
        """In the machine: before_install, each installer, after_install."""
        actions = build.machine_actions
        if "before_install" in actions:
            cmd = actions["before_install"]
            job.log("--- before_install")
            await run_in_machine(job, vm, vm_type, cmd.script, cmd.args, cmd.timeout)
        for name in installers:
            script, args = build.install.command(name, vm.name)
            job.log(f"--- installing {name}")
            await run_in_machine(job, vm, vm_type, script, args, build.install.timeout)
        if "after_install" in actions:
            cmd = actions["after_install"]
            job.log("--- after_install")
            await run_in_machine(job, vm, vm_type, cmd.script, cmd.args, cmd.timeout)

    def build_job(build: "builds.Build", source: str, kind: str = "develop", version: str | None = None,
                  tag: str | None = None, commits: dict[str, dict] | None = None, flow: dict | None = None) -> Job:
        if build.recipe is not None:
            what = {"build": "Build", "test": "Test", "install": "Install", "script": "Script"}[build.recipe.type]
            return jobs.submit(f"{what} {build.label or build.name} ({kind})", [build.key], source,
                               lambda job: run_recipe(job, build, kind, version, tag, commits, flow), kind="build")
        return jobs.submit(f"Build {build.label or build.name}", [build.key], source,
                           lambda job: run_build(job, build), kind="build")

    def sync_problems(build: "builds.Build") -> list[str]:
        """What keeps the build's files from reaching its machines on links:
        a space of sync missing, not synced (scope linked), or not with that link."""
        links = sorted({r.link for r in build.build_on if r.link})
        if not links or build.recipe is not None:
            # a recipe's files reach a linked machine with the recipe itself
            return []
        if not build.sync:
            return [f"build_on names machines of {', '.join(links)}, but sync names no shared space: "
                    "its files do not reach them"]
        try:
            config = vmshares.load(settings.vm_shares_file)
        except ConfigError as exc:
            return [f"sync: {exc}"]
        out = []
        for space, _ in build.sync:
            share = config.shares.get(space)
            if share is None:
                out.append(f"sync: no shared space {space}")
            elif share.scope != "linked":
                out.append(f"sync: the shared space {space} is not synced with links (scope local)")
            else:
                missing = [lk for lk in links if lk not in share.links]
                if missing:
                    out.append(f"sync: the shared space {space} is not synced with {', '.join(missing)}")
        return out

    def build_rows() -> list[dict]:
        """The builds defined, as the Jobs page and omniacli build list show
        them: their definition, what is wrong in the machines they name, the
        build job of each that runs now and its last one."""
        defined = defined_builds()
        try:
            vms = virtual_machines()
        except HTTPException:
            vms = {}
        problems = builds.check_machines(defined, vms, set(settings.link_targets))
        destinations = upload_destinations()
        for name, build in defined.items():
            for kind, target in (build.recipe.upload.items() if build.recipe is not None else ()):
                try:
                    uploads.resolve(destinations, target)
                except uploads.UploadError as exc:
                    problems.append(f"{name}: upload of a {kind} build: {exc}")
            for given in (build.recipe.inputs if build.recipe is not None else ()):
                other = defined.get(given.recipe)
                if other is None or other.recipe is None:
                    problems.append(f"{name}: input {given.name}: no recipe {given.recipe}")
                elif not other.recipe.publish:
                    problems.append(f"{name}: input {given.name}: the recipe {given.recipe} publishes nothing")
        problems += [f"{name}: {p}" for name, build in defined.items() for p in sync_problems(build)]
        out = []
        for name, build in sorted(defined.items(), key=lambda kv: kv[0].lower()):
            running = jobs.running_on(build.key)
            last = next((j for j in reversed(jobs.jobs.values())
                         if j.kind == "build" and j.instances == [build.key]), None)
            history = buildhistory.load(settings.builds_dir, name) if build.recipe is not None else []
            out.append({"name": name, **builds.to_dict(build),
                        "history": [{**{k: e.get(k) for k in ("version", "status", "started", "finished", "job",
                                                              "numbered_by", "type")}, "kind": buildhistory.kind_of(e)}
                                    for e in reversed(history[-HISTORY_ROWS:])],
                        "problems": [p.split(": ", 1)[1] for p in problems if p.startswith(f"{name}: ")],
                        "send": credentials_to_send(build),
                        "job": running.id if running else None,
                        "estimate": buildhistory.estimate((running.result or {}).get("progress") or {})
                        if running else None,
                        "last": {"id": last.id, "status": last.status, "finished": last.finished,
                                 "error": last.error, "machine": (last.result or {}).get("machine", ""),
                                 "installs": (last.result or {}).get("installs", {})} if last else None})
        return out

    @app.get("/api/builds", dependencies=[Depends(admin)])
    async def builds_list():
        """The builds defined (build_rows)."""
        return {"builds": build_rows()}

    @app.get("/api/builds/{name}/history", dependencies=[Depends(admin)])
    async def build_history(name: str):
        """Every build of a recipe, newest first, with its version, the
        commits of each repository and the files it made (buildhistory.py)."""
        if not builds.BUILD_NAME.fullmatch(name):
            return refuse(f"No build {name}", status.HTTP_404_NOT_FOUND)
        return {"builds": list(reversed(await asyncio.to_thread(buildhistory.load, settings.builds_dir, name)))}

    @app.get("/api/builds/machines", dependencies=[Depends(admin)])
    async def build_machines():
        """The machines of this OmniaCLI a build may name, for the build
        wizard: role, whether its commands can run (an account saved), and
        the links whose machines it may name too."""
        out = []
        types = vm_types()
        for vm in sorted(virtual_machines().values(), key=lambda v: v.name.lower()):
            vm_type = types.get(vm.type) if not vm.error else None
            why = vm.error or (f"no type {vm.type}" if vm_type is None else vm_type.available() or
                               ("" if vm_type.can_run_commands else f"a machine of type {vm.type} runs no commands"))
            account = await machine_account(vm, vm_type) if not why else ""
            if not why and vm_type.uses_credentials and not account:
                why = "no account saved: its commands cannot run"
            out.append({"name": vm.name, "label": vm.label, "role": vm.role, "account": account, "why": why})
        return {"machines": out, "links": sorted(settings.link_targets)}

    builds_lock = asyncio.Lock()

    def upload_destinations() -> dict[str, "uploads.Destination"]:
        try:
            return uploads.load(settings.uploads_file)
        except uploads.UploadError:
            return {}

    @app.get("/api/uploads", dependencies=[Depends(admin)])
    async def uploads_list():
        """The upload destinations of the builds (uploads.py), without their
        passwords."""
        try:
            found = await asyncio.to_thread(uploads.load, settings.uploads_file)
        except uploads.UploadError as exc:
            return refuse(str(exc), 500)
        return {"destinations": [d.public() for _, d in sorted(found.items())]}

    @app.post("/api/uploads/save")
    async def uploads_save(payload: dict = Body(...), me: Principal = Depends(admin)):
        """A destination added or changed ({name, protocol, host, port,
        username, password, key, host_key, channels}); an empty password
        keeps the saved one."""
        if me.kind == "build":
            return refuse("A build cannot change the upload destinations")
        name = str(payload.get("name") or "").strip()
        try:
            found = await asyncio.to_thread(uploads.load, settings.uploads_file)
            data = {k: payload.get(k) for k in ("protocol", "host", "port", "username", "password", "key",
                                                  "host_key", "channels")}
            old = found.get(name)
            if not data.get("password") and old is not None and old.protocol == data.get("protocol") \
                    and old.host == str(data.get("host") or "").strip():
                data["password"] = old.password
            found[name] = uploads.check(name, data)
            await asyncio.to_thread(uploads.save, settings.uploads_file, found)
        except uploads.UploadError as exc:
            return refuse(str(exc))
        except OSError as exc:
            return refuse(f"Cannot write {settings.uploads_file}: {exc}", 500)
        return {"ok": True, "destination": found[name].public()}

    @app.post("/api/uploads/delete")
    async def uploads_delete(payload: dict = Body(...), me: Principal = Depends(admin)):
        if me.kind == "build":
            return refuse("A build cannot change the upload destinations")
        name = str(payload.get("name") or "").strip()
        try:
            found = await asyncio.to_thread(uploads.load, settings.uploads_file)
        except uploads.UploadError as exc:
            return refuse(str(exc), 500)
        if name not in found:
            return refuse(f"No upload destination {name}", status.HTTP_404_NOT_FOUND)
        used = sorted(n for n, b in defined_builds().items()
                      if b.recipe is not None and any(t.split(":")[0] == name for t in b.recipe.upload.values()))
        if used:
            return refuse(f"{name} is where {', '.join(used)} upload{'s' if len(used) == 1 else ''}: "
                          f"change {'it' if len(used) == 1 else 'them'} first")
        del found[name]
        await asyncio.to_thread(uploads.save, settings.uploads_file, found)
        return {"ok": True}

    @app.post("/api/uploads/scan", dependencies=[Depends(admin)])
    async def uploads_scan(payload: dict = Body(...)):
        """The host keys an sftp server shows now, with their fingerprints:
        the admin compares them with the server's before saving them."""
        try:
            return {"keys": await uploads.scan_host_key(str(payload.get("host") or "").strip(),
                                                        int(payload["port"]) if payload.get("port") else None)}
        except (uploads.UploadError, ValueError) as exc:
            return refuse(str(exc))

    @app.post("/api/builds/save")
    async def build_save(payload: dict = Body(...), me: Principal = Depends(admin)):
        """Add a build, or change one (original: its name before). A machine
        of this OmniaCLI it names that has no role gets the role it has
        there (build_on: build, install_on: test)."""
        original = str(payload.get("original") or "").strip()
        name = str(payload.get("name") or "").strip()
        data = {k: payload[k] for k in builds.KEYS if payload.get(k) not in (None, "", [], {}) and k != "kept_by"}
        try:
            build = builds.parse_build(name, data)
        except ConfigError as exc:
            return refuse(str(exc))
        async with builds_lock:
            defined = defined_builds()
            if original and original not in defined:
                return refuse(f"No build {original}", status.HTTP_404_NOT_FOUND)
            if original and defined[original].kept_by:
                return refuse(f"The build {original} is kept by the link {defined[original].kept_by}: "
                              "change it there")
            if name != original and name in defined:
                return refuse(f"A build named {name} already exists")
            if original and (jobs.running_on(f"build/{original}") or jobs.is_busy(f"build/{original}")):
                return refuse(f"The build {original} is running: change it when it ends")
            defined.pop(original, None)
            defined[name] = build
            try:
                await asyncio.to_thread(builds.save, settings.builds_file, defined)
            except OSError as exc:
                return refuse(f"Cannot write {settings.builds_file}: {exc}", 500)
        async with vms_lock:
            vms = virtual_machines()
            roles = [(r.vm, "build") for r in build.build_on if not r.link] + \
                [(r.vm, "test") for r in build.install_on if not r.link]
            given = []
            for vm_name, role in roles:
                vm = vms.get(vm_name)
                if vm is not None and not vm.role and not vm.error and vm_name not in given:
                    vm.role = role
                    given.append(vm_name)
            if given:
                try:
                    await asyncio.to_thread(virtualmachines.save, settings.virtual_machines_file, vms, vm_types())
                except OSError as exc:
                    return refuse(f"Saved, but the roles not written to {settings.virtual_machines_file}: {exc}",
                                  500)
        notes = await sync_recipe(build, me.name)
        row = next(r for r in build_rows() if r["name"] == name)
        return {"ok": True, "problems": row["problems"], "roles_given": given, "sent": notes}

    @app.post("/api/builds/{name}/delete", dependencies=[Depends(admin)])
    async def build_delete(name: str):
        """Take a build off the definitions (its jobs stay in the list)."""
        async with builds_lock:
            defined = defined_builds()
            if name not in defined:
                return refuse(f"No build {name}", status.HTTP_404_NOT_FOUND)
            if jobs.is_busy(f"build/{name}"):
                return refuse(f"The build {name} is running: delete it when it ends")
            del defined[name]
            try:
                await asyncio.to_thread(builds.save, settings.builds_file, defined)
            except OSError as exc:
                return refuse(f"Cannot write {settings.builds_file}: {exc}", 500)
        return {"ok": True}

    def builds_credentials() -> list[dict]:
        """The builds' git credentials (gitcredentials.BUILDS_SCOPE), as the pages show them."""
        try:
            return credential_rows(gitcredentials.load(settings.credentials_file), gitcredentials.BUILDS_SCOPE)
        except gitcredentials.CredentialError:
            return []

    def build_kind(payload: dict) -> str | None:
        """The kind of build a run asks for ({"kind": develop, test or
        production}); before the kinds {"test": true} (the default) took the
        newest commits, now a develop build, and {"test": false} the branch;
        None: no such kind."""
        kind = payload.get("kind")
        if kind is None:
            return "production" if payload.get("test", True) is False else "develop"
        return kind if kind in buildsources.KINDS else None

    async def build_sources(job: Job, build: "builds.Build", kind: str,
                            pinned: dict[str, dict] | None = None) -> dict:
        """The recipe's repositories fetched (merged and pushed for a test or
        production build) and exported (buildsources.py); pinned: the
        commits of a test or an install recipe."""
        try:
            options = await asyncio.to_thread(gitcredentials.builds_options, settings.credentials_file)
        except gitcredentials.CredentialError as exc:
            raise JobFailed(f"the builds' git credentials: {exc}") from None
        found = await buildsources.prepare(job, build.recipe, build.name, settings.builds_dir, options, kind,
                                           pinned)
        job.result = {**(job.result or {}), "kind": kind, "sources": found}
        return found

    @app.post("/api/builds/{name}/sources")
    async def build_sources_run(name: str, payload: dict = Body(default={}), me: Principal = Depends(admin)):
        """A recipe's sources made ready, as a job: its repositories fetched,
        each one's commit chosen by the kind of build (develop: its
        development branch; test: its candidate branch, the development
        branches merged into it and pushed; production: its branch, the
        candidate branch merged into it and pushed) and exported to the
        build's sources folder."""
        if me.kind == "build":
            return refuse("A build cannot start a build")
        build = defined_builds().get(name)
        if build is None:
            return refuse(f"No build {name}", status.HTTP_404_NOT_FOUND)
        if build.recipe is None:
            return refuse(f"The build {name} is made by a script: its sources are the script's business")
        kind = build_kind({"kind": "develop", **payload})
        if kind is None:
            return refuse(f"A build is {', '.join(buildsources.KINDS)}")
        job = jobs.submit(f"Sources of {build.label or build.name} ({kind})",
                          [build.key], f"manual: {me}", lambda job: build_sources(job, build, kind), kind="build")
        return {"job": job.id}

    @app.post("/api/builds/{name}/linked")
    async def build_linked_save(name: str, payload: dict = Body(...), me: Principal = Depends(admin)):
        """A recipe a linked OmniaCLI sends to be built here, on the machine
        its build_on names: kept as one of this OmniaCLI's builds, kept_by
        that link (only it changes it)."""
        if me.kind != "link":
            return refuse("Only a linked OmniaCLI sends a recipe here")
        data = {k: payload[k] for k in (*builds.LINKED_KEYS, "build_on") if payload.get(k) not in (None, "", [], {})}
        data["kept_by"] = me.name
        try:
            build = builds.parse_build(name, data)
        except ConfigError as exc:
            return refuse(str(exc))
        if build.recipe is None or any(r.link for r in build.build_on):
            return refuse("A recipe built on a machine of this OmniaCLI is needed")
        async with builds_lock:
            defined = defined_builds()
            was = defined.get(name)
            if was is not None and was.kept_by != me.name:
                return refuse(f"A build {name} of this OmniaCLI exists already"
                              + (f", kept by {was.kept_by}" if was.kept_by else "") + ": give the recipe another name")
            if was == build:
                return {"ok": True, "changed": False}
            if jobs.is_busy(build.key):
                return refuse(f"The build {name} is running here: it is sent again at its next run")
            defined[name] = build
            try:
                await asyncio.to_thread(builds.save, settings.builds_file, defined)
            except OSError as exc:
                return refuse(f"Cannot write {settings.builds_file}: {exc}", 500)
        return {"ok": True, "changed": True}

    def build_kept_for(name: str, me: Principal):
        """The recipe a linked OmniaCLI keeps here (it sends its inputs),
        or the refusal."""
        if me.kind != "link":
            return None, refuse("Only the linked OmniaCLI that keeps a recipe sends its inputs")
        build = defined_builds().get(name)
        if build is None or build.kept_by != me.name:
            return None, refuse(f"No build {name} kept by {me.name}", status.HTTP_404_NOT_FOUND)
        if jobs.is_busy(build.key):
            return None, refuse(f"The build {name} is running here", status.HTTP_409_CONFLICT)
        return build, None

    @app.post("/api/builds/{name}/inputs/clear")
    async def build_inputs_clear(name: str, me: Principal = Depends(admin)):
        """The inputs folder of a linked OmniaCLI's recipe made again empty,
        before it sends them (send_inputs)."""
        build, refused = build_kept_for(name, me)
        if refused is not None:
            return refused
        await asyncio.to_thread(buildinputs.clear, settings.builds_dir, build.name)
        return {"ok": True}

    @app.post("/api/builds/{name}/inputs/{given}/{file}")
    async def build_input_file(request: Request, name: str, given: str, file: str, sha256: str = "",
                               me: Principal = Depends(admin)):
        """A file of an input of a linked OmniaCLI's recipe (the raw body),
        checked against its sha256, then put in {inputs}\\<given> (a .zip
        unpacked there: buildinputs.place)."""
        build, refused = build_kept_for(name, me)
        if refused is not None:
            return refused
        if not builds.REPOSITORY_NAME.fullmatch(given) or not buildinputs.FILE_NAME.fullmatch(file) \
                or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            return refuse("An input's name, a file name and its sha256 are needed")
        root = buildinputs.folder(settings.builds_dir, build.name)
        root.mkdir(parents=True, exist_ok=True)
        part = root / f".{given}.{file}.part"
        digest = hashlib.sha256()
        try:
            with open(part, "wb") as fh:
                async for chunk in request.stream():
                    digest.update(chunk)
                    await asyncio.to_thread(fh.write, chunk)
        except ClientDisconnect:
            part.unlink(missing_ok=True)
            return refuse(f"{file}: the transfer was interrupted")
        if digest.hexdigest() != sha256:
            part.unlink(missing_ok=True)
            return refuse(f"{file}: its sha256 is {digest.hexdigest()}, not {sha256}")
        try:
            await asyncio.to_thread(buildinputs.place, root / given, file, part)
        except JobFailed as exc:
            return refuse(str(exc))
        return {"ok": True}

    @app.get("/api/builds/{name}/results/{file}", dependencies=[Depends(admin)])
    async def build_result_file(name: str, file: str):
        """A file of a recipe's output, as a linked OmniaCLI that ran the
        build takes it back."""
        if name not in defined_builds() or "/" in file or "\\" in file or file.startswith("."):
            return refuse(f"No result {file} of {name}", status.HTTP_404_NOT_FOUND)
        path = buildsources.work_dir(settings.builds_dir, name) / "output" / file
        if not path.is_file() or path.is_symlink():
            return refuse(f"No result {file} of {name}", status.HTTP_404_NOT_FOUND)
        return FileResponse(path, media_type="application/octet-stream", filename=file)

    @app.post("/api/builds/credentials/send")
    async def build_credentials_send(payload: dict = Body(...), me: Principal = Depends(admin)):
        """An admin's Send: the builds' credential of a host goes to a linked
        OmniaCLI, now and, when it changes, by itself after."""
        link = settings.link_targets.get(str(payload.get("link") or ""))
        host = str(payload.get("host") or "").strip().lower()
        if link is None:
            return refuse(f"No link {payload.get('link')}", status.HTTP_404_NOT_FOUND)
        cred = builds_credentials_here().get(host)
        if cred is None:
            return refuse(f"No builds' credential of {host} here", status.HTTP_404_NOT_FOUND)
        try:
            await send_credential(link, host, cred, me.name)
        except JobFailed as exc:
            return refuse(str(exc), status.HTTP_502_BAD_GATEWAY)
        return {"ok": True}

    @app.post("/api/builds/{name}/run")
    async def build_run(name: str, payload: dict = Body(default={}), me: Principal = Depends(admin)):
        """Run a build: a job, queued behind a build of the same that runs. A
        recipe's: {"kind": develop (the default), test or production}
        (build_kind); its version is the next of its history (buildhistory.py), or for
        a recipe a link sent the one that link gives ({"version": ...}), with
        the tag that link puts on what it builds ({"tag": ...})."""
        if me.kind == "build":
            return refuse("A build cannot start a build")
        build = defined_builds().get(name)
        if build is None:
            return refuse(f"No build {name}", status.HTTP_404_NOT_FOUND)
        version = payload.get("version")
        kind = build_kind(payload)
        if kind is None:
            return refuse(f"A build is {', '.join(buildsources.KINDS)}")
        builds_it = build.recipe is None or build.recipe.type == "build"
        if build.recipe is not None and build.kept_by:
            # a test or an install carries the version of the build it took, or none
            if not isinstance(version, str) or not (buildhistory.valid(version) or (not builds_it and not version)):
                return refuse(f"The recipe {name} was sent by the link {build.kept_by}, which numbers its builds: "
                              "run it there")
        elif version is not None:
            return refuse(f"{name} numbers its own builds: no version is given to it" if builds_it else
                          f"{name} carries the version of the build it takes (its inputs): no version is given to it")
        tag = payload.get("tag")
        if tag is not None and (not builds_it or version is None or not isinstance(tag, str)
                                or not buildsources.tag_of(kind, version, tag)):
            return refuse(f"{tag!r} is not the tag of a {kind} build {version}")
        commits = payload.get("commits")
        if commits is not None:
            # the commits a link chose: a test's or an install's, or a flow's
            names = {r.name for r in build.recipe.repositories} if build.recipe is not None else set()
            if not build.kept_by or not isinstance(commits, dict) or any(
                    n not in names or not isinstance(c, dict) or not re.fullmatch(r"[0-9a-f]{40}", str(c.get("commit")))
                    for n, c in commits.items()):
                return refuse("commits are the commits a linked OmniaCLI chose, by repository")
            commits = {n: {"commit": c["commit"], "from": str(c.get("from") or "")[:200],
                           "branch": str(c.get("branch") or "")[:200]} for n, c in commits.items()}
        return {"job": build_job(build, f"manual: {me}", kind=kind, version=version, tag=tag, commits=commits).id}

    # --- flows (flows.py) ----------------------------------------------------------

    flows_lock = asyncio.Lock()
    # the approval blocks waiting for an answer: {(flow job, block): future of (approved, by)}
    approvals: dict[tuple[str, str], asyncio.Future] = {}

    def flows_file() -> Path:
        return settings.builds_file.parent / "flows.yaml"

    def defined_flows() -> dict[str, "flows.Flow"]:
        try:
            return flows.load(flows_file())
        except ConfigError as exc:
            raise HTTPException(500, str(exc)) from None

    def flow_rows() -> list[dict]:
        """The flows defined, as the Jobs page shows them: blocks, lines,
        columns in time, what keeps one from running, its running and last run."""
        recipes = {n for n, b in defined_builds().items() if b.recipe is not None}
        out = []
        for name, flow in sorted(defined_flows().items(), key=lambda kv: kv[0].lower()):
            key = f"flow/{name}"
            running = jobs.running_on(key)
            last = next((j for j in reversed(jobs.jobs.values()) if j.kind == "flow" and j.instances == [key]), None)
            asking = [b for b, s in ((running.result or {}).get("blocks", {}) if running else {}).items()
                      if s.get("asking")]
            # the drawing's states: the run going on, else the last one
            states = ((running.result or {}).get("blocks") if running else None) \
                or ((last.result or {}).get("blocks") if last else None) or {}
            out.append({"name": name, **flows.to_dict(flow), "columns": flow.columns(), "asking": asking,
                        "states": states,
                        "problems": flows.problems(flow, recipes),
                        "job": running.id if running else None,
                        "last": {"id": last.id, "status": last.status, "finished": last.finished,
                                 "error": last.error, "blocks": (last.result or {}).get("blocks", {})} if last else None})
        return out

    async def run_flow(job: Job, flow: "flows.Flow", kind: str) -> None:
        """A run of the flow: the sources of every recipe taken once
        (buildsources.flow_sources), then each block's recipe run as its own
        job when every block before it succeeded, with the commits taken and
        the versions the blocks before it made; blocks with nothing between
        them at the same time; a block after one that did not succeed
        skipped. Stopping the flow stops its blocks' jobs."""
        defined = defined_builds()
        missing = flows.problems(flow, {n for n, b in defined.items() if b.recipe is not None})
        if missing:
            raise JobFailed("; ".join(missing))
        recipes = {block: defined[recipe] for block, recipe in flow.recipes().items()}
        repo_blocks = flow.repository_blocks()
        given = {buildsources.repository_key(r.url) for r in repo_blocks.values()}
        # a recipe takes a repository a repository block gives only after it
        for block, build in recipes.items():
            for repo in build.recipe.repositories:
                key = buildsources.repository_key(repo.url)
                if key in given and not any(buildsources.repository_key(repo_blocks[a].url) == key
                                            for a in flow.ancestors(block) if a in repo_blocks):
                    raise JobFailed(f"block {block}: {repo.url} is given by a repository block of the flow, "
                                    f"and no line brings {block} after it")
        author = None
        if repo_blocks:
            email = settings.user_email(flow.by) if flow.by else ""
            if not email:
                raise JobFailed(f"the repository blocks commit as the flow's author, "
                                f"{flow.by or 'nobody'}, who has no email: set it on the Users page")
            author = (flow.by, email)
        checks = flow.check_blocks()
        asks = flow.approve_blocks()
        state = {block: flows.to_dict(dataclasses.replace(flow, blocks={block: r}, links=[], when={}))["blocks"][block]
                 for block, r in flow.blocks.items()}
        state = {block: ({"recipe": s} if isinstance(s, str) else dict(s)) | {"status": "waiting"}
                 for block, s in state.items()}
        job.result = {"kind": kind, "flow": flow.name, "blocks": state,
                      # the drawing (_flow_chart.html) of the run's page
                      "chart": {"name": flow.name, "columns": flow.columns(),
                                **{k: v for k, v in flows.to_dict(flow).items() if k in ("blocks", "links")}}}
        job.log(f"--- {kind} run of the flow {flow.name}: "
                + " | ".join(", ".join(column) for column in flow.columns()))
        try:
            options = await asyncio.to_thread(gitcredentials.builds_options, settings.credentials_file)
        except gitcredentials.CredentialError as exc:
            raise JobFailed(f"the builds' git credentials: {exc}") from None
        job.log("--- the sources, taken once for the whole run")
        taken = await buildsources.flow_sources(job, [b.recipe for b in recipes.values()], f"flow-{flow.name}",
                                                settings.builds_dir, options, kind, given)
        job.result["sources"] = taken
        versions: dict[str, str] = {}
        # what each repository block ended on: {block: {commit, branch, from}}
        made: dict[str, dict] = {}

        def commits_for(block: str) -> dict[str, dict]:
            """The flow's sources, with what the repository blocks before it made."""
            out = dict(taken)
            for a in flow.ancestors(block):
                if a in made:
                    out[buildsources.repository_key(repo_blocks[a].url)] = made[a]
            return out

        async def repository_step(block: str) -> dict:
            key = buildsources.repository_key(repo_blocks[block].url)
            start = next((made[a] for a in reversed(flow.ancestors(block))
                          if a in made and buildsources.repository_key(repo_blocks[a].url) == key), None)
            return await buildsources.repository_block(job, repo_blocks[block], f"flow-{flow.name}-{block}",
                                                       settings.builds_dir, options, author, start)

        def check_step(block: str) -> None:
            """A check block: the junit xml files among the results of the
            block it checks, in that recipe's output folder."""
            check = checks[block]
            output = buildsources.work_dir(settings.builds_dir, flow.blocks[check.block]) / "output"
            names = state[check.block].get("results") or []
            counts = flows.junit_counts([output / n for n in names if n.lower().endswith(".xml")])
            if not counts["files"]:
                raise JobFailed(f"{check.block} made no junit xml result ({', '.join(names) or 'no result'})")
            holds, read = flows.check_holds(check, counts)
            state[block]["read"] = read
            job.log(f"--- {block}: {check.block}: {read}")
            if not holds:
                raise JobFailed(f"{check} does not hold ({read})")

        async def approval_step(block: str) -> None:
            """Waits for an admin's answer (the job's page, the Flows list)
            until the block's time runs out."""
            ask = asks[block]
            future = asyncio.get_running_loop().create_future()
            approvals[(job.id, block)] = future
            deadline = datetime.datetime.now() + datetime.timedelta(seconds=ask.seconds)
            state[block].update(asking=True, until=deadline.isoformat(timespec="seconds"))
            job.log(f"--- {block}: waiting for an admin to approve: {ask.question} "
                    f"(until {deadline:%Y-%m-%d %H:%M})")
            try:
                approved, by = await asyncio.wait_for(future, ask.seconds)
            except asyncio.TimeoutError:
                raise JobFailed(f"nobody answered within {ask.within}") from None
            finally:
                approvals.pop((job.id, block), None)
                state[block].pop("asking", None)
            state[block]["by"] = by
            if not approved:
                raise JobFailed(f"refused by {by}")
            job.log(f"--- {block}: approved by {by}")

        def line_holds(a: str, b: str) -> bool:
            status_a, wanted = state[a]["status"], flow.condition(a, b)
            if wanted == "success":
                return status_a == SUCCESS
            if wanted == "failed":
                return status_a in ("failed", "interrupted")
            return status_a in (SUCCESS, "failed", "interrupted")

        waiting: dict[asyncio.Future, str] = {}
        try:
            while True:
                for block in flows.order(flow):
                    entry = state[block]
                    if entry["status"] != "waiting":
                        continue
                    before = flow.before(block)
                    if any(state[a]["status"] in ("waiting", "running") for a in before):
                        continue
                    unmet = [a for a in before if not line_holds(a, block)]
                    if unmet:
                        entry["status"] = "skipped"
                        job.log(f"--- {block}: skipped (" + ", ".join(
                            f"{a} {state[a]['status']}, the line waits for {flow.condition(a, block)}"
                            for a in unmet) + ")")
                        continue
                    if block in checks:
                        try:
                            check_step(block)
                            entry["status"] = SUCCESS
                            job.log(f"--- {block}: success, {checks[block]} holds")
                        except JobFailed as exc:
                            entry.update(status="failed", error=str(exc))
                            job.log(f"--- {block}: failed: {exc}")
                        # the blocks after it may start now
                        waiting[asyncio.ensure_future(asyncio.sleep(0))] = ""
                        continue
                    if block in repo_blocks:
                        entry.update(status="running", job=job.id)
                        job.log(f"--- {block}: the repository {repo_blocks[block].name}")
                        waiting[asyncio.ensure_future(repository_step(block))] = block
                        continue
                    if block in asks:
                        entry.update(status="running", job=job.id)
                        waiting[asyncio.ensure_future(approval_step(block))] = block
                        continue
                    child = build_job(recipes[block], f"flow {flow.name}: {job.source}", kind=kind,
                                      flow={"commits": commits_for(block), "versions": dict(versions)})
                    entry.update(status="running", job=child.id)
                    job.log(f"--- {block}: {flow.blocks[block]} started (job {child.id})")
                    waiting[asyncio.ensure_future(jobs.wait(child))] = block
                if not waiting:
                    break
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                for future in done:
                    block = waiting.pop(future)
                    if not block:
                        continue
                    entry = state[block]
                    if block in asks:
                        try:
                            future.result()
                            entry["status"] = SUCCESS
                        except JobFailed as exc:
                            entry.update(status="failed", error=str(exc))
                            job.log(f"--- {block}: failed: {exc}")
                        continue
                    if block in repo_blocks:
                        try:
                            made[block] = future.result()
                            entry.update(status=SUCCESS, commit=made[block]["commit"], branch=made[block]["branch"])
                            job.log(f"--- {block}: success, {made[block]['branch']} {made[block]['commit']}")
                        except (JobFailed, OSError) as exc:
                            entry.update(status="failed", error=str(exc))
                            job.log(f"--- {block}: failed: {exc}")
                        continue
                    child = future.result()
                    entry = state[block]
                    result = child.result or {}
                    entry.update(status=child.status, version=result.get("version", ""),
                                 results=list(result.get("results") or []))
                    if child.status == SUCCESS and recipes[block].recipe.type == "build" and result.get("version"):
                        versions[flow.blocks[block]] = result["version"]
                    job.log(f"--- {block}: {child.status}"
                            + (f", version {result['version']}" if result.get("version") else "")
                            + (f": {child.error}" if child.error else ""))
        except asyncio.CancelledError:
            for future, block in waiting.items():
                future.cancel()
                if not block:
                    continue
                if block not in repo_blocks and block not in asks:
                    jobs.stop(state[block]["job"], f"the flow {flow.name}")
                state[block]["status"] = "stopped"
            raise
        # a block skipped because its line's condition was not met (one
        # waiting for a failure that did not come) is no failure of the run
        bad = [b for b, entry in state.items() if entry["status"] in ("failed", "stopped", "interrupted")]
        if bad:
            raise JobFailed("blocks that did not succeed: "
                            + ", ".join(f"{b} ({state[b]['status']})" for b in bad))

    @app.post("/api/flows/runs/{job_id}/{block}/answer")
    async def flow_answer(job_id: str, block: str, payload: dict = Body(...), me: Principal = Depends(admin)):
        """An admin's answer to an approval block of a running flow:
        {"approve": true} or false. A person answers: a logged-in user."""
        if me.kind != "user":
            return refuse("A person approves: an admin logged in, not a token or a link")
        approve = payload.get("approve")
        if approve not in (True, False):
            return refuse("approve is true or false")
        future = approvals.get((job_id, block))
        if future is None or future.done():
            return refuse(f"The block {block} of job {job_id} is not waiting for an answer", status.HTTP_404_NOT_FOUND)
        future.set_result((approve, me.name))
        return {"ok": True}

    # /flows/new registered first (the lower decorator), before /flows/{name} takes it
    @app.get("/flows/{name}", dependencies=[Depends(admin)])
    @app.get("/flows/new", dependencies=[Depends(admin)])
    async def flow_page(request: Request, name: str = ""):
        """A flow on a page of its own (new: an empty one): its form, its
        drawing, its last runs."""
        flow = None
        if name:
            found = defined_flows().get(name)
            if found is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, f"No flow {name}")
            flow = {"name": name, **flows.to_dict(found)}
        recipes = sorted((n for n, b in defined_builds().items() if b.recipe is not None), key=str.lower)
        runs = [j for j in reversed(jobs.jobs.values()) if j.kind == "flow" and j.instances == [f"flow/{name}"]][:20] \
            if name else []
        return _TEMPLATES.TemplateResponse(
            request, "flow.html",
            {"flow": flow, "flows_file": flows_file(), "defined": [{"name": n} for n in recipes], "runs": runs,
             "flow_json": markupsafe.Markup(json.dumps(flow or {}).replace("<", "\\u003c")),
             "problems": flows.problems(found, set(recipes)) if flow else []})

    @app.get("/api/flows", dependencies=[Depends(admin)])
    async def flows_list():
        return {"flows": flow_rows()}

    @app.post("/api/flows/save")
    async def flow_save(payload: dict = Body(...), me: Principal = Depends(admin)):
        """Add a flow, or change one (original: its name before). Who saves
        it becomes its author, who makes the commits of its repository
        blocks: a user with an email (Users page)."""
        original = str(payload.get("original") or "").strip()
        name = str(payload.get("name") or "").strip()
        try:
            flow = flows.parse(name, {k: payload[k] for k in ("label", "blocks", "links", "stage") if k in payload})
        except ConfigError as exc:
            return refuse(str(exc))
        if flow.repository_blocks():
            if me.kind != "user" or not settings.user_email(me.name):
                return refuse("Its repository blocks commit as who saves it: "
                              + ("a user saves it" if me.kind != "user" else
                                 f"{me.name} has no email; set it on the Users page"))
        flow.by = me.name if me.kind == "user" else ""
        async with flows_lock:
            found = defined_flows()
            if original and original not in found:
                return refuse(f"No flow {original}", status.HTTP_404_NOT_FOUND)
            if name != original and name in found:
                return refuse(f"A flow named {name} already exists")
            if original and jobs.is_busy(f"flow/{original}"):
                return refuse(f"The flow {original} is running: change it when it ends")
            found.pop(original, None)
            found[name] = flow
            try:
                await asyncio.to_thread(flows.save, flows_file(), found)
            except OSError as exc:
                return refuse(f"Cannot write {flows_file()}: {exc}", 500)
        row = next(r for r in flow_rows() if r["name"] == name)
        return {"ok": True, "problems": row["problems"], "columns": row["columns"]}

    @app.post("/api/flows/{name}/delete", dependencies=[Depends(admin)])
    async def flow_delete(name: str):
        async with flows_lock:
            found = defined_flows()
            if name not in found:
                return refuse(f"No flow {name}", status.HTTP_404_NOT_FOUND)
            if jobs.is_busy(f"flow/{name}"):
                return refuse(f"The flow {name} is running: delete it when it ends")
            del found[name]
            try:
                await asyncio.to_thread(flows.save, flows_file(), found)
            except OSError as exc:
                return refuse(f"Cannot write {flows_file()}: {exc}", 500)
        return {"ok": True}

    @app.post("/api/flows/{name}/run")
    async def flow_run(name: str, payload: dict = Body(default={}), me: Principal = Depends(admin)):
        """Run a flow, in its own stage (flows.Flow.stage), a job."""
        if me.kind == "build":
            return refuse("A build cannot start a flow")
        flow = defined_flows().get(name)
        if flow is None:
            return refuse(f"No flow {name}", status.HTTP_404_NOT_FOUND)
        kind = flow.stage
        if payload.get("kind") not in (None, "", kind):
            return refuse(f"The flow {name} runs in its own stage, {kind}: change the flow to run it in another")
        job = jobs.submit(f"Flow {flow.label or name} ({kind})", [f"flow/{name}"], f"manual: {me}",
                          lambda job: run_flow(job, flow, kind), kind="flow")
        return {"job": job.id}

    @app.post("/api/virtual-machines/{name}/run/{command}")
    async def vm_run(name: str, command: str, backup: bool = True, me: Principal = Depends(admin)):
        """Run a command of the machine, by its name: a job of the machine, or
        of its backup on a linked OmniaCLI (backup=0: not, as a linked
        OmniaCLI asks it)."""
        return await machine_route(name, "run", me, {"command": command}, backup)

    def link_holder(me: Principal, hold: str) -> str:
        """The holder of a machine held for a linked OmniaCLI's build: its
        link and the build's id there (two links never share a hold)."""
        return f"link {me.name}/{hold}"

    def machine_unusable(vm: "virtualmachines.VirtualMachine | None", types: dict) -> str:
        """Why the machine cannot run a build's steps, "" when it can."""
        vm_type = types.get(vm.type) if vm is not None and not vm.error else None
        return ("no such machine" if vm is None else vm.error or
                (f"no type {vm.type}" if vm_type is None else vm_type.available() or
                 ("" if vm_type.can_run_commands else f"a machine of type {vm.type} runs no commands")))

    @app.post("/api/virtual-machines/{name}/hold")
    async def vm_hold(name: str, payload: dict = Body(...), me: Principal = Depends(admin)):
        """A build of a linked OmniaCLI takes the machine: only its steps
        (script with hold) run on it until it lets it go (release), or until
        no step of it ran for _HOLD_LEASE seconds. 409 when it is busy or
        held by another."""
        hold = str(payload.get("hold") or "").strip()
        if me.kind != "link" or not hold:
            return refuse("Only a linked OmniaCLI's build holds a machine, naming its build (hold)")
        expire_holds()
        vms, types = virtual_machines(), vm_types()
        vm = vms.get(name)
        why = machine_unusable(vm, types)
        if why:
            return refuse(f"{name}: {why}", status.HTTP_404_NOT_FOUND if vm is None else 400)
        holder = link_holder(me, hold)
        if build_holding.get(vm.key) == holder:
            return {"ok": True}
        if vm.key in build_holding:
            return refuse(f"{name} is taken by the build {build_holding[vm.key]}", status.HTTP_409_CONFLICT)
        if machine_wanted(machine_keys(vm, types[vm.type])):
            return refuse(f"{name} is busy", status.HTTP_409_CONFLICT)
        build_holding[vm.key] = holder
        hold_seen[vm.key] = time.monotonic()
        cancel_idle(vm.key)
        _logger.info("%s held for %s", name, holder)
        return {"ok": True}

    @app.post("/api/virtual-machines/{name}/release")
    async def vm_release(name: str, payload: dict = Body(...), me: Principal = Depends(admin)):
        """The linked OmniaCLI's build lets the machine go (its steps still
        running stopped): free for every job again."""
        hold = str(payload.get("hold") or "").strip()
        if me.kind != "link" or not hold:
            return refuse("Only a linked OmniaCLI's build lets a machine go, naming its build (hold)")
        vm = virtual_machines().get(name)
        if vm is None:
            return refuse(f"No virtual machine {name}", status.HTTP_404_NOT_FOUND)
        holder = link_holder(me, hold)
        if build_holding.get(vm.key) != holder:
            return {"ok": True, "held": False}
        let_go(vm.key, holder)
        _logger.info("%s let go by %s", name, holder)
        return {"ok": True, "held": True}

    # --- a VM copied to a linked OmniaCLI (vmcopy.py) -----------------------

    def vm_storages() -> dict[str, Path]:
        try:
            return vmcopy.load_storages(settings.vm_storages_file)
        except ConfigError as exc:
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from None

    def a_storage(name: str) -> Path:
        folder = vm_storages().get(name)
        if folder is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No storage {name or '(none)'} for virtual machines")
        return folder

    async def storage_rows() -> list[dict]:
        return [await asyncio.to_thread(vmcopy.storage_row, n, f) for n, f in sorted(vm_storages().items())]

    @app.get("/api/vm-storages", dependencies=[Depends(admin)])
    async def vm_storages_list():
        """Where copied VMs can be kept here, and what this computer has."""
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") >> 20
        return {"storages": await storage_rows(), "vbox": vbox.available(),
                "memory_mb": memory, "cpus": os.cpu_count() or 1}

    @app.post("/api/vm-storages/save", dependencies=[Depends(admin)])
    async def vm_storage_save(payload: dict = Body(...)):
        """A storage added: a folder OmniaCLI can write."""
        name, folder = str(payload.get("name") or "").strip(), str(payload.get("folder") or "").strip()
        async with vms_lock:
            storages = vm_storages()
            if name in storages:
                return refuse(f"A storage named {name} already exists")
            try:
                storages = vmcopy.parse_storages({**{n: str(f) for n, f in storages.items()}, name: folder})
            except ConfigError as exc:
                return refuse(str(exc))
            problem = vmcopy.storage_problem(storages[name])
            if problem:
                return refuse(f"{folder}: {problem}")
            try:
                await asyncio.to_thread(vmcopy.save_storages, settings.vm_storages_file, storages)
            except OSError as exc:
                return refuse(f"Cannot write {settings.vm_storages_file}: {exc}", 500)
        return {"ok": True}

    @app.post("/api/vm-storages/{name}/delete", dependencies=[Depends(admin)])
    async def vm_storage_delete(name: str):
        """The storage taken off the list: its folder and VMs stay."""
        async with vms_lock:
            a_storage(name)
            storages = vm_storages()
            del storages[name]
            try:
                await asyncio.to_thread(vmcopy.save_storages, settings.vm_storages_file, storages)
            except OSError as exc:
                return refuse(f"Cannot write {settings.vm_storages_file}: {exc}", 500)
        return {"ok": True}

    @app.post("/api/vm-storages/{name}/incoming/{key}/delete", dependencies=[Depends(admin)])
    async def vm_incoming_delete(name: str, key: str):
        """What came of a copy that was not finished, deleted."""
        if jobs.is_busy(f"vm-copy/{key}"):
            return refuse("A job is making that VM")
        try:
            await asyncio.to_thread(vmcopy.discard, a_storage(name), key)
        except (vmcopy.CopyRefused, OSError) as exc:
            return refuse(str(exc))
        return {"ok": True}

    async def copy_problem(name: str, vm: str, uuid: str, type_name: str) -> str:
        """Why a VM cannot be taken here, "" when it can."""
        if not vbox.available():
            return "VirtualBox is not installed here"
        if type_name not in ("vbox_linux", "vbox_windows") or type_name not in vm_types():
            return f"no type {type_name or '(none)'} of VirtualBox machine here"
        if name in virtual_machines():
            return f"a virtual machine named {name} already exists"
        for other, other_uuid in vbox.parse_list(await vbox.vbox("list", "vms")):
            if other == vm or other_uuid == uuid:
                return f"VirtualBox has the VM {other} already ({other_uuid})"
        return ""

    # what the receiving side does

    @app.post("/api/vm-copies/{key}/begin", dependencies=[Depends(admin)])
    async def vm_copy_begin(key: str, payload: dict = Body(...)):
        """A VM is about to come: what is here of it already."""
        storage = a_storage(str(payload.get("storage") or ""))
        vm = str(payload.get("vm") or "")
        if jobs.is_busy(f"vm-copy/{key}"):
            return refuse("A job is making that VM: wait for its end")
        try:
            problem = await copy_problem(str(payload.get("name") or ""), vm, str(payload.get("uuid") or ""),
                                         str(payload.get("type") or ""))
            if problem:
                return refuse(problem)
            here, there = (await vbox.vbox("--version")).strip(), str(payload.get("vbox") or "")
            if vmcopy.version_of(here) < vmcopy.version_of(there):
                return refuse(f"VirtualBox is {here} here and {there} there: an older one cannot open the VM")
            if not isinstance(payload.get("files"), list):
                return refuse("No files")
            if (storage / vm).exists():
                return refuse(f"{storage / vm} exists already")
            have = await asyncio.to_thread(vmcopy.begin, storage, key, vm, payload["files"])
        except (vmcopy.CopyRefused, vbox.VBoxError, OSError, TypeError, ValueError, AttributeError) as exc:
            return refuse(str(exc))
        return {"have": have}

    @app.post("/api/vm-copies/{key}/block", dependencies=[Depends(admin)])
    async def vm_copy_block(request: Request, key: str, storage: str, path: str, offset: int):
        """A part of a file (the raw body), written at its end; 409 with the
        file's size when offset is not it."""
        folder = a_storage(storage)
        if jobs.is_busy(f"vm-copy/{key}"):
            return refuse("A job is making that VM")
        data = bytearray()
        try:
            async for chunk in request.stream():
                data += chunk
                if len(data) > vmcopy.BLOCK:
                    return refuse(f"more than {vmcopy.BLOCK} bytes at once", 413)
        except ClientDisconnect:
            return refuse(f"{path}: the transfer was interrupted")
        try:
            size = await asyncio.to_thread(vmcopy.append, folder, key, path, offset, bytes(data))
        except vmcopy.OffsetMismatch as exc:
            return JSONResponse({"error": str(exc), "size": exc.size}, status_code=status.HTTP_409_CONFLICT)
        except vmcopy.CopyRefused as exc:
            return refuse(str(exc))
        except OSError as exc:
            return refuse(f"{path}: {exc.strerror or exc}", 500)
        return {"size": size}

    @app.post("/api/vm-copies/{key}/finish")
    async def vm_copy_finish(key: str, payload: dict = Body(...), me: Principal = Depends(admin)):
        """Everything came: a job checks it, gives the VM to VirtualBox and
        adds its machine, with its account."""
        storage = a_storage(str(payload.get("storage") or ""))
        machine = payload.get("machine")
        sums = payload.get("sums")
        if not isinstance(machine, dict) or not isinstance(sums, dict):
            return refuse("No machine, or no sums")
        name, vm, uuid = str(machine.get("name") or ""), str(payload.get("vm") or ""), str(payload.get("uuid") or "")
        try:
            memory_mb, cpus = int(payload["memory_mb"]), int(payload["cpus"])
        except (KeyError, TypeError, ValueError):
            return refuse("No memory or CPUs")

        async def action(job):
            try:
                problem = await copy_problem(name, vm, uuid, str(machine.get("type") or ""))
                if problem:
                    raise JobFailed(problem)
                job.log("--- checking what came (sha256)")
                await asyncio.to_thread(vmcopy.verify, storage, key, {str(k): str(v) for k, v in sums.items()})
                config = await asyncio.to_thread(vmcopy.settle, storage, key, vm)
                registered = False
                try:
                    job.log(f"--- {config}: given to VirtualBox")
                    await vmcopy.register(job, config, uuid, memory_mb, cpus)
                    registered = True
                    saved = await vm_save(machine)
                    if isinstance(saved, JSONResponse):
                        raise JobFailed(f"the machine {name}: {json.loads(saved.body).get('error')}")
                except BaseException:
                    if registered:
                        await vbox.vbox("unregistervm", uuid)
                    await asyncio.to_thread(vmcopy.unsettle, storage, key, vm)
                    raise
                await asyncio.to_thread(vmcopy.forget, storage, key)
            except (vmcopy.CopyRefused, vbox.VBoxError, OSError) as exc:
                raise JobFailed(str(exc)) from None
            except HTTPException as exc:
                raise JobFailed(str(exc.detail)) from None
            job.log(f"--- {name} is a virtual machine of this OmniaCLI, stopped")
        step = jobs.submit(f"Receive the VM {name} from {me.name}", [f"vm-copy/{key}", f"vm/{name}"], str(me), action,
                           kind="machine", machines=[name])
        return {"job": step.id}

    # what the sending side does

    @app.get("/api/vm-copies/targets")
    async def vm_copy_targets(link: str, me: Principal = Depends(admin)):
        """The storages of a linked OmniaCLI, for the Copy to... form."""
        target = settings.link_targets.get(link)
        if target is None:
            return refuse(f"No link {link}", status.HTTP_404_NOT_FOUND)
        try:
            resp = await link_clients.client(target).get("/api/vm-storages",
                                                         headers=link_headers(target, me.name, "admin"))
        except httpx.HTTPError as exc:
            return refuse(f"{link} does not answer: {describe_error(exc)}", status.HTTP_502_BAD_GATEWAY)
        if resp.status_code == 404:
            return refuse(f"The OmniaCLI of {link} is older and takes no VM: update it", 502)
        if resp.status_code != 200:
            return refuse(str(linkcopy.refused(target, resp, "its storages", needs="admin")), 502)
        return resp.json()

    @app.post("/api/virtual-machines/{name}/copy")
    async def vm_copy(name: str, payload: dict = Body(...), me: Principal = Depends(admin)):
        """The machine's VM copied to a linked OmniaCLI: a job."""
        vm = a_machine(name)
        if vm.error:
            return refuse(vm.error)
        if vm.type not in ("vbox_linux", "vbox_windows"):
            return refuse(f"{name} is no VirtualBox VM: it cannot be copied")
        vm_type = vm_types()[vm.type]
        link = settings.link_targets.get(str(payload.get("link") or ""))
        if link is None:
            return refuse(f"No link {payload.get('link') or '(none)'}")
        storage, new_name = str(payload.get("storage") or ""), str(payload.get("name") or "").strip() or name
        if not storage:
            return refuse("No storage chosen")
        expire_holds()
        if vm.key in build_holding:
            return refuse(f"{name} is taken by the build {build_holding[vm.key]}")
        try:
            before = await vbox.machine(vm.options["vm"])
            memory_mb = int(payload.get("memory_mb") or before.memory_mb)
            cpus = int(payload.get("cpus") or before.cpus)
        except vbox.VBoxError as exc:
            return refuse(str(exc))
        except (TypeError, ValueError):
            return refuse("Memory and CPUs are numbers")
        if not 256 <= memory_mb <= 1 << 20 or not 1 <= cpus <= 256:
            return refuse("Memory from 256 MB, CPUs from 1")
        if before.state not in ("poweroff", "aborted"):
            return refuse(f"{name} is {before.state}: shut it down first, a copy needs it stopped")

        async def action(job):
            key = vmcopy.copy_key(before.uuid)
            headers = link_headers(link, me.name, "admin")
            sender = vmcopy.Sender(job, link_clients.client(link), link, headers, storage, key)
            try:
                info = await vmcopy.details(before.uuid)
                if info.get("VMState") not in ("poweroff", "aborted"):
                    raise JobFailed(f"{name} is {info.get('VMState')}: a copy needs it stopped")
                files = await asyncio.to_thread(vmcopy.vm_files, info)
                folder = Path(info["CfgFile"]).parent
                version = (await vbox.vbox("--version")).strip()
            except (vmcopy.CopyRefused, vbox.VBoxError, OSError) as exc:
                raise JobFailed(f"{name}: {exc}") from None
            job.log(f"--- {folder}: {len(files)} files, {sum(f.size for f in files) / 2**30:.1f} GiB, "
                    f"to {link.name} ({storage})")
            resp = await sender.post(f"/api/vm-copies/{key}/begin", "the list of its files", json={
                "storage": storage, "vm": before.name, "uuid": before.uuid, "name": new_name, "type": vm.type,
                "vbox": version,
                "files": [{"path": f.path, "size": f.size, "mtime_ns": f.mtime_ns} for f in files]})
            if resp.status_code != 200:
                raise linkcopy.refused(link, resp, f"the VM {new_name}", needs="admin")
            try:
                sums = await sender.send(folder, files, resp.json()["have"])
            except (vmcopy.CopyRefused, OSError) as exc:
                raise JobFailed(f"{name}: {exc}") from None
            own = virtualmachines.to_dict(vm, vm_type)
            machine = {"name": new_name, "type": vm.type, "label": vm.label, "role": vm.role,
                       "values": {**{k: v for k, v in own.items() if k not in virtualmachines.CORE_KEYS},
                                  "vm": before.name},
                       "commands": own.get("commands") or {}}
            account = vm_passwords().get(before.uuid)
            if account:
                machine.update(guest_user=account.get("user", ""), guest_password=account["password"])
            resp = await sender.post(f"/api/vm-copies/{key}/finish", "its end", json={
                "storage": storage, "vm": before.name, "uuid": before.uuid, "memory_mb": memory_mb, "cpus": cpus,
                "sums": sums, "machine": machine})
            if resp.status_code != 200:
                raise linkcopy.refused(link, resp, f"the VM {new_name}", needs="admin")
            data = await linkcopy.follow_job(job, link_clients.client(link), link, headers, resp.json()["job"],
                                             f"the VM {new_name}", stop_there=True)
            if data["status"] != "success":
                raise JobFailed(f"on {link.name}: {data['status']}: {data.get('error') or 'no reason given'}")
            job.log(f"--- {new_name} is on {link.name}, stopped. {name} stays here as it was")
        step = jobs.submit(f"Copy {name} to {link.name}",
                           [*machine_keys(vm, vm_type), f"link/{link.name}/vm/{new_name}"], f"manual: {me}", action,
                           kind="machine", machines=[name])
        return {"job": step.id}

    @app.post("/api/virtual-machines/{name}/script")
    async def vm_script(name: str, payload: dict = Body(...), me: Principal = Depends(admin)):
        """Run a program or script of the machine given by its path, once
        (an admin's: the named commands are the everyday ones)."""
        return await machine_route(name, "script", me, payload)

    @app.post("/api/virtual-machines/{name}/{what}")
    async def vm_action(name: str, what: str, me: Principal = Depends(admin)):
        """Start, shut down, restart or power off a machine: a job of it."""
        if what not in _VM_ACTIONS:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No action {what}")
        return await machine_route(name, what, me)

    async def machines_for_mcp() -> list[dict]:
        """The machines as their rows show them, for list_machines."""
        try:
            vms = virtual_machines()
        except HTTPException as exc:
            raise virtualmachines.MachineRefused(str(exc.detail), exc.status_code) from None
        keep = ("name", "label", "type", "describe", "state", "detail", "ready", "busy", "error",
                "backup_text", "commands", "can_run", "can_poweroff", "account")
        return [{k: row[k] for k in keep} for row in await asyncio.gather(*(vm_row(vm) for vm in vms.values()))]

    @app.post("/api/vms/{vm}/start", dependencies=[Depends(admin)])
    async def vm_start(vm: str):
        m = await a_vm(vm)
        if not m.stopped:
            return refuse(f"{m.name} is {m.state}")
        try:
            await vbox.start_vm(m)
        except vbox.VBoxError as exc:
            return refuse(str(exc))
        return {"ok": True}

    @app.post("/api/vms/{vm}/shutdown", dependencies=[Depends(admin)])
    async def vm_shutdown(vm: str):
        """The power button: the guest shuts down by itself."""
        return await vm_stop(vm, "shutdown")

    @app.post("/api/vms/{vm}/poweroff", dependencies=[Depends(admin)])
    async def vm_poweroff(vm: str):
        """The plug pulled out."""
        return await vm_stop(vm, "poweroff")

    async def vm_stop(vm: str, how: str):
        m = await a_vm(vm)
        if m.state not in ("running", "paused"):
            return refuse(f"{m.name} is {m.state}")
        try:
            await vbox.stop_vm(m, how)
        except vbox.VBoxError as exc:
            return refuse(str(exc))
        return {"ok": True}

    @app.post("/api/vms/{vm}/template/set", dependencies=[Depends(admin)])
    async def vm_template_set(vm: str, payload: dict = Body(...), me: Principal = Depends(admin)):
        """Mark a VM as a template, with root's password in it (guestcontrol
        logs in with it in the VMs made from it)."""
        m = await a_vm(vm)
        label = str(payload.get("label") or "").strip()[:200]
        password = str(payload.get("password") or "")
        if not m.stopped:
            return refuse(f"{m.name} is {m.state}: a template is cloned shut down")
        problems = await vbox.template_problems(m)
        if problems:
            return refuse(f"{m.name} cannot be a template: " + "; ".join(problems))
        if not password and m.uuid not in vm_passwords():
            return refuse("Root's password in the VM is needed: OmniaCLI logs in with it in the VMs made from it")
        async with vm_lock:
            if password:
                known = vm_passwords()
                known[m.uuid] = {"name": m.name, "user": vbox.GUEST_USER, "password": password}
                try:
                    await asyncio.to_thread(vbox.save_passwords, settings.vm_passwords_file, known)
                except OSError as exc:
                    return refuse(f"Cannot write {settings.vm_passwords_file}: {exc}", 500)
            try:
                await vbox.set_extradata(m.uuid, vbox.TEMPLATE_KEY, {
                    "label": label, "by": me.name, "at": datetime.date.today().isoformat()})
            except vbox.VBoxError as exc:
                return refuse(str(exc))
        return {"ok": True}

    @app.post("/api/vms/{vm}/template/unset", dependencies=[Depends(admin)])
    async def vm_template_unset(vm: str):
        m = await a_vm(vm)
        async with vm_lock:
            try:
                await vbox.set_extradata(m.uuid, vbox.TEMPLATE_KEY, None)
            except vbox.VBoxError as exc:
                return refuse(str(exc))
            known = vm_passwords()
            if known.pop(m.uuid, None) is not None:
                await asyncio.to_thread(vbox.save_passwords, settings.vm_passwords_file, known)
        return {"ok": True}

    @app.post("/api/vms/{vm}/password", dependencies=[Depends(admin)])
    async def vm_password(vm: str):
        """Root's password of a template or of a VM made here: to an admin, on asking."""
        m = await a_vm(vm)
        known = vm_passwords().get(m.uuid)
        if not known:
            return refuse(f"OmniaCLI keeps no password of {m.name}", status.HTTP_404_NOT_FOUND)
        return {"ok": True, "user": known.get("user", vbox.GUEST_USER), "password": known["password"]}

    @app.post("/api/vms/create")
    async def vm_create(payload: dict = Body(...), me: Principal = Depends(admin)):
        vbox_needed()
        try:
            spec = vbox.NewMachine(template=str(payload.get("template") or ""), name=str(payload.get("name") or "").strip(),
                                   disk_gb=int(payload.get("disk_gb") or 0), cpus=int(payload.get("cpus") or 0),
                                   memory_mb=int(payload.get("memory_mb") or 0))
        except (TypeError, ValueError):
            return refuse("Disk, CPUs and memory are numbers")
        try:
            existing = {m.name for m in await vbox.machines()}
            vbox.check_new(spec, existing, set(settings.link_targets))
        except vbox.VBoxError as exc:
            return refuse(str(exc))
        except ValueError as exc:
            return refuse(str(exc))
        template = await a_vm(spec.template)
        if template.template is None:
            return refuse(f"{template.name} is not a template")
        try:
            public = await sshlinks.ensure_key(ssh_tunnels.folder)
        except (sshlinks.SshError, OSError) as exc:
            return refuse(f"OmniaCLI's SSH key: {exc}", 500)
        here = re.sub(r"[^A-Za-z0-9._@-]+", "-", socket.gethostname())[:64] or "omniacli"

        async def save_link(link: LinkTarget) -> None:
            async with links_lock:
                if link.name in settings.link_targets:
                    raise JobFailed(f"A link named {link.name} was made meanwhile: the VM's is not saved")
                refused = await store_links({**settings.link_targets, link.name: link})
                if refused is not None:
                    raise JobFailed(f"Cannot save the link {link.name}")

        async def action(job):
            link = await vbox.create(job, spec, passwords_file=settings.vm_passwords_file,
                                     private_dir=settings.vm_passwords_file.parent, public_key=public,
                                     link_name_here=here, save_link=save_link)
            job.log(f"--- link {link.name} saved: {link.ssh.user}@{link.ssh.host}, OmniaCLI at {link.url}")
            state = None
            for _ in range(max(1, int(vbox.TUNNEL_WAIT / vbox.POLL))):
                state = ssh_tunnels.status(link.name)
                if state and state["state"] == "up":
                    job.log("SSH tunnel up")
                    return
                await asyncio.sleep(vbox.POLL)
            job.log(f"The SSH tunnel is not up yet ({(state or {}).get('detail') or 'starting'}): see the Links page")

        job = jobs.submit(f"Create VM {spec.name} from {template.name}",
                          [f"vms/{spec.name}", f"vms/{template.name}"], f"manual: {me}", action)
        return {"job": job.id}

    # --- the shell of an instance ---------------------------------------

    @app.get("/static/{name}")
    async def static_file(name: str):
        if name not in _STATIC_FILES:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No such file")
        return FileResponse(_STATIC / name, media_type=_STATIC_FILES[name],
                            headers={"Cache-Control": "private, max-age=86400"})

    def shell_folder(instance: Instance) -> Path | None:
        """Where the shell of an instance starts: its first repository."""
        return instance.repositories[0].path if instance.repositories else None

    def claude_run(instance: Instance):
        # Claude Code in the instance's Claude folder (no folder: no Claude)
        if instance.claude_dir is None:
            return f"{instance.key} has no Claude folder"
        return shell.CLAUDE_COMMAND, {}, True

    def psql_run(instance: Instance):
        # the plugin's database client; the page ends with it
        found = instance.plugin.db_shell(instance)
        if found is None:
            return f"{instance.key} has no database shell"
        command, env = found
        return command, env, False

    def app_run(instance: Instance):
        # the plugin's application console (Odoo: odoo-bin shell); the page ends with it
        found = instance.plugin.app_shell(instance)
        if found is None:
            return f"{instance.key} has no application shell"
        _, command, env = found
        return command, env, False

    # the shells of an instance: kind -> (where it starts, what it runs:
    # (command first, its environment, the shell stays after it), or why
    # the instance has none of that kind)
    shell_kinds = {
        "shell": (shell_folder, lambda instance: (None, {}, True)),
        "claude": (lambda instance: instance.claude_dir, claude_run),
        "psql": (shell_folder, psql_run),
        "app": (shell_folder, app_run),
    }

    def shell_refused(instance: Instance, kind: str) -> str | None:
        """Why this machine does not open that shell: on a server nobody gets
        a shell of OmniaCLI's own user, whatever the role, also through a
        link; its Shell opens in the user's sandbox (sandboxed)."""
        if settings.machine == MACHINE_DEVELOPMENT or sandboxed(kind):
            return None
        # psql and the application console run as another user (run_as, Docker)
        as_service = {"psql": instance.plugin.db_shell_as_service,
                      "app": instance.plugin.app_shell_as_service}.get(kind)
        if as_service is not None and not as_service(instance):
            return None
        return f"This machine is a server: no {kind} as OmniaCLI's own user"

    def sandboxed(kind: str) -> bool:
        """The Shell of a server: the login shell of the user's sandbox."""
        return kind == "shell" and settings.machine != MACHINE_DEVELOPMENT

    def sandbox_owner(me: Principal) -> tuple[str, str | None]:
        """(the local user whose sandbox me opens, why none), refused when
        that user is disabled or there is none (a link acting for nobody here)."""
        owner = me.name if me.kind == "user" else (me.acts_as if me.kind == "link" else "")
        if not owner:
            return "", ("This machine is a server: its Shell opens in the sandbox of a user of this machine, "
                        "and this link acts for none (an admin here chooses one on the Users page)")
        if owner not in settings.users:
            return owner, f"No user {owner} on this machine"
        if settings.user_disabled(owner):
            return owner, f"The user {owner} is disabled"
        return owner, None

    def shell_instance(server: str, role: str, kind: str) -> Instance:
        active_server(server)
        instance = get_instance(server, role)
        refused = shell_refused(instance, kind)
        if refused:
            raise HTTPException(status.HTTP_403_FORBIDDEN, refused)
        run = shell_kinds[kind][1](instance)
        if isinstance(run, str):
            raise HTTPException(status.HTTP_404_NOT_FOUND, run)
        return instance

    async def shell_page(request: Request, server: str, role: str, kind: str, me: Principal):
        instance = shell_instance(server, role, kind)
        folder, run = shell_kinds[kind]
        command, _, stay = run(instance)
        found = instance.plugin.app_shell(instance) if kind == "app" else None
        context = {
            "instance": instance, "folder": folder(instance), "kind": kind, "command": command, "stay": stay,
            "label": found[0] if found else None,
            "system_user": pwd.getpwuid(os.getuid()).pw_name, "shell": shell.login_shell()[0],
            "drops": shell.drops_folder(instance.server, instance.role), "drop_days": shell.DROP_DAYS,
            "drop_max": shell.DROP_MAX, "sandbox": None}
        if sandboxed(kind):
            owner, refused = sandbox_owner(me)
            if refused:
                raise HTTPException(status.HTTP_403_FORBIDDEN, refused)
            context.update(sandbox={"owner": owner, "mb": settings.user_sandbox_mb(owner)}, folder=None,
                           shell=shell.SANDBOX_SHELL[0])
        return _TEMPLATES.TemplateResponse(request, "shell.html", context)

    async def shell_socket(websocket: WebSocket, server: str, role: str, kind: str, me: Principal):
        """A login shell of the user running OmniaCLI, in the instance's first
        repository, or running claude in its Claude folder (developer: a user
        here, or a link acting for one)."""
        await websocket.accept()
        srv = settings.servers.get(server)
        instance = srv.instances.get(role) if srv is not None and srv.active else None
        if not me.can("developer"):
            await websocket.close(1008, "The developer role is required")
            return
        if instance is None:
            await websocket.close(1008, f"No instance {server}/{role}")
            return
        refused = shell_refused(instance, kind)
        if refused:
            await websocket.close(1008, refused)
            return
        folder, run = shell_kinds[kind]
        run = run(instance)
        if isinstance(run, str):
            await websocket.close(1008, run)
            return
        command, env, stay = run
        ip = websocket.client.host if websocket.client else ""
        who = f", acting for {me.on_behalf}" if me.on_behalf else ""
        what = f"{instance.key} {kind}" if command else instance.key
        owner, as_user = me.name if me.kind == "user" else "", ""
        if sandboxed(kind):
            owner, refused = sandbox_owner(me)
            if refused:
                await websocket.close(1008, refused[:120])
                return
            try:
                made = await sandboxops.ensure(owner, settings.user_sandbox_mb(owner))
            except sandboxops.SandboxError as exc:
                _logger.warning("sandbox of %s: %s", owner, exc)
                with contextlib.suppress(RuntimeError):
                    await websocket.close(1011, f"The sandbox of {owner}: {exc}"[:120])
                return
            as_user = made["user"]
            what = f"{what} in the sandbox {as_user} of {owner} ({made['mb']} MB)"
        access_log.record("shell", me.kind, me.name, ip, f"{what} opened{who}")
        opened = time.monotonic()
        try:
            await shell.serve(websocket, folder(instance), command, env, stay,
                              live=live_shells, owner=owner, as_user=as_user)
        except OSError as exc:
            _logger.warning("shell of %s: %s", instance.key, exc)
            with contextlib.suppress(RuntimeError):
                await websocket.close(1011, f"The shell did not start: {exc}"[:120])
        finally:
            minutes = round((time.monotonic() - opened) / 60)
            access_log.record("shell", me.kind, me.name, ip, f"{what} closed after {minutes} min{who}")

    async def shell_upload(request: Request, server: str, role: str, kind: str, name: str, me: Principal):
        """A file dropped on the terminal of a shell (the raw body), into the
        instance's drops folder: the page types the path it answers. Allowed
        where that shell opens, for whom may open it (a link too)."""
        instance = shell_instance(server, role, kind)
        if sandboxed(kind):
            # OmniaCLI's user cannot write in a sandbox's home
            return refuse("Files cannot be dropped on the shell of a sandbox", status.HTTP_403_FORBIDDEN)
        name = shell.drop_name(name)
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > shell.DROP_MAX:
            return refuse(f"{name}: more than {shell.DROP_MAX >> 20} MiB", 413)
        folder = shell.drops_folder(instance.server, instance.role)
        shell.prune_drops(folder)
        probe = folder if folder.is_dir() else Path(shell.login_shell()[1])
        free = shutil.disk_usage(probe).free
        if free - (int(length) if length.isdigit() else 0) < puller.MIN_FREE:
            return refuse(f"{name}: {free >> 20} MiB free here, not enough", status.HTTP_507_INSUFFICIENT_STORAGE)
        try:
            dest = await shell.save_drop(folder, name, request.stream())
        except shell.DropRefused as exc:
            return refuse(str(exc), 413)
        except ClientDisconnect:
            return refuse(f"{name}: the upload was interrupted")
        who = f", acting for {me.on_behalf}" if me.on_behalf else ""
        access_log.record("shell", me.kind, me.name, request.client.host if request.client else "",
                          f"{instance.key} {kind}: {dest.name} dropped ({dest.stat().st_size} bytes){who}")
        return {"path": str(dest)}

    async def link_shell_socket(websocket: WebSocket, name: str, server: str, role: str, kind: str,
                                me: Principal):
        """The shell of a linked instance's server, as the link, with at most our role."""
        await websocket.accept()
        try:
            link = a_usable_link(name, me)
        except HTTPException as exc:
            await websocket.close(1008, str(exc.detail)[:120])
            return
        try:
            await proxy_websocket(websocket, link, f"servers/{server}/{role}/{kind}/ws",
                                  link_headers(link, me.name, me.role))
        except Exception as exc:  # refused, unreachable, closed: said to the page
            with contextlib.suppress(RuntimeError):
                await websocket.close(1011, f"link {name}: {describe_error(exc)}"[:120])

    def shell_routes(kind: str) -> None:
        """The page and the WebSockets of one kind of shell (a path each: a
        /servers/{server}/{role}/{kind} would catch the plugins' routes)."""
        @app.get(f"/servers/{{server}}/{{role}}/{kind}", name=f"{kind}_page")
        async def page(request: Request, server: str, role: str, me: Principal = Depends(developer)):
            return await shell_page(request, server, role, kind, me)

        @app.post(f"/servers/{{server}}/{{role}}/{kind}/upload", name=f"{kind}_upload")
        async def upload(request: Request, server: str, role: str, name: str = "",
                         me: Principal = Depends(developer)):
            return await shell_upload(request, server, role, kind, name, me)

        @app.websocket(f"/servers/{{server}}/{{role}}/{kind}/ws", name=f"{kind}_socket")
        async def socket(websocket: WebSocket, server: str, role: str, me: Principal = Depends(current_user)):
            await shell_socket(websocket, server, role, kind, me)

        @app.websocket(f"/links/{{name}}/servers/{{server}}/{{role}}/{kind}/ws", name=f"link_{kind}_socket")
        async def link_socket(websocket: WebSocket, name: str, server: str, role: str,
                              me: Principal = Depends(current_user)):
            await link_shell_socket(websocket, name, server, role, kind, me)

    for kind in shell_kinds:
        shell_routes(kind)

    # --- tunnels -----------------------------------------------------------

    @app.websocket("/servers/{server}/{role}/tunnel/ws")
    async def tunnel_socket(websocket: WebSocket, server: str, role: str,
                            me: Principal = Depends(current_user)):
        """One connection of a tunnel opened by a linked OmniaCLI (or by a
        user here), to the instance's web interface; ?probe=1 only says
        whether it can be reached."""
        await websocket.accept()
        if me.kind == "token":
            await websocket.close(1008, "An MCP token cannot open a tunnel")
            return
        srv = settings.servers.get(server)
        instance = srv.instances.get(role) if srv is not None and srv.active else None
        if instance is None:
            await websocket.close(1008, f"No instance {server}/{role}")
            return
        if instance.plugin.tunnel_address(instance, "/") is None:
            await websocket.close(1008, f"{instance.key} has no web port")
            return
        if websocket.query_params.get("probe"):
            ip = websocket.client.host if websocket.client else ""
            who = f", acting for {me.on_behalf}" if me.on_behalf else ""
            access_log.record("tunnel", me.kind, me.name, ip, f"{instance.key} opened{who}")
            await websocket.close(1000, "ready")
            return
        await tunnel.serve_far(websocket, lambda path: instance.plugin.tunnel_address(instance, path))

    def tunnel_url(request: Request, found: tunnel.Tunnel) -> str:
        """The address of a tunnel, as the browser reaches this OmniaCLI."""
        wildcard = found.bind in ("0.0.0.0", "::")
        host = (request.url.hostname or "localhost") if wildcard else found.bind
        host = f"[{host}]" if ":" in host else host
        return f"http://{host}:{found.port}/"

    def tunnel_rows(request: Request, me: Principal) -> list[dict]:
        rows = []
        for found in tunnels.tunnels.values():
            row = found.to_dict()
            row["url"] = tunnel_url(request, found)
            row["can_close"] = found.owner == me.name or me.can("admin")
            rows.append(row)
        return rows

    def tunnel_user(me: Principal) -> Principal:
        if me.kind != "user":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a user who logs in here may open a tunnel")
        return me

    @app.get("/tunnels")
    async def tunnels_page(request: Request, me: Principal = Depends(current_user)):
        tunnel_user(me)
        rows = await remote_servers(me)
        return _TEMPLATES.TemplateResponse(request, "tunnels.html", {
            "tunnels": tunnel_rows(request, me), "servers": [r for r in rows if "error" not in r],
            "errors": [r for r in rows if "error" in r], "options": settings.options})

    @app.get("/api/tunnels")
    async def tunnels_list(request: Request, me: Principal = Depends(current_user)):
        return tunnel_rows(request, tunnel_user(me))

    @app.post("/api/tunnels/open")
    async def tunnels_open(request: Request, payload: dict = Body(...), me: Principal = Depends(current_user)):
        tunnel_user(me)
        link = usable_links(me).get(str(payload.get("link") or ""))
        server, role = str(payload.get("server") or ""), str(payload.get("role") or "")
        if link is None:
            return refuse(f"No link {payload.get('link')}")
        if not server or role not in ("production", "test"):
            return refuse("Choose a server and an instance (production or test)")
        try:
            found = await tunnels.open(link, server, role, me.name, me.role)
        except tunnel.TunnelError as exc:
            return refuse(str(exc))
        return {**found.to_dict(), "url": tunnel_url(request, found)}

    @app.post("/api/tunnels/{tunnel_id}/close")
    async def tunnels_close(tunnel_id: str, me: Principal = Depends(current_user)):
        tunnel_user(me)
        found = tunnels.tunnels.get(tunnel_id)
        if found is None:
            return refuse("No such tunnel (closed already?)", status.HTTP_404_NOT_FOUND)
        if found.owner != me.name and not me.can("admin"):
            return refuse("Only who opened it, or an admin, closes a tunnel", status.HTTP_403_FORBIDDEN)
        await tunnels.close(tunnel_id, f"closed by {me.name}")
        return {"ok": True}

    # --- groups of the Dashboard ----------------------------------------

    @app.get("/groups")
    async def groups_page(request: Request, me: Principal = Depends(admin)):
        """The groups of the Dashboard's lists: servers and linked instances."""
        return _TEMPLATES.TemplateResponse(
            request, "groups.html",
            {"lists": {name: [g.to_dict() for g in settings.groups.get(name, [])] for name in listgroups.LISTS},
             "known": {"servers": [srv.name for srv in settings.active_servers()],
                       "links": sorted(settings.link_targets)},
             "groups_file": settings.groups_file},
        )

    @app.post("/api/groups/save", dependencies=[Depends(admin)])
    async def groups_save(payload: dict = Body(...)):
        """The groups of every list: {lists: {servers: [...], links: [...]}}."""
        try:
            lists = listgroups.parse_lists({"lists": payload.get("lists") or {}})
        except listgroups.GroupsError as exc:
            return refuse(str(exc))
        try:
            await asyncio.to_thread(listgroups.save, settings.groups_file, lists)
        except OSError as exc:
            return refuse(f"Cannot write {settings.groups_file}: {exc}", 500)
        settings.groups = lists
        return {"ok": True}

    # --- pullers this instance relays ----------------------------------

    pullers_lock = asyncio.Lock()

    def puller_answer(exc: puller.PullerRefused) -> JSONResponse:
        return refuse(str(exc), exc.status)

    def puller_link(me: Principal) -> str:
        """The link a puller's request comes from: only links take part."""
        if me.kind != "link":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "A puller is used by a linked OmniaCLI only")
        return me.name

    async def puller_message(request: Request, key: str) -> dict | None:
        """The envelope (a mapping) at key of the JSON body, at most
        puller.MAX_MESSAGE bytes; None when key is missing or null."""
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > puller.MAX_MESSAGE:
                raise puller.PullerRefused(f"a message is at most {puller.MAX_MESSAGE >> 20} MiB", 413)
        try:
            data = json.loads(bytes(body) or b"{}")
        except ValueError:
            raise puller.PullerRefused("the body is not JSON") from None
        if not isinstance(data, dict):
            raise puller.PullerRefused("the body is not a JSON object")
        value = data.get(key)
        if value is not None and not isinstance(value, dict):
            raise puller.PullerRefused(f"{key} is not an envelope")
        return value

    def wait_param(request: Request) -> float:
        try:
            return float(request.query_params.get("wait", 0))
        except ValueError:
            raise puller.PullerRefused("wait is a number of seconds") from None

    @app.get("/api/pullers")
    async def puller_list(me: Principal = Depends(current_user)):
        """The pullers the calling link takes part in, and its part."""
        link = puller_link(me)
        return {"pullers": [{"name": d.name, "part": d.part(link)}
                            for d in settings.pullers.values() if d.part(link)]}

    @app.post("/api/pullers/{name}/producer")
    async def puller_producer(request: Request, name: str, me: Principal = Depends(current_user)):
        """The producer's poll: its report (if any) is kept, then the
        commands for it, waiting up to ?wait= seconds for one."""
        link = puller_link(me)
        try:
            pullers.member(name, link, "producer")
            report = await puller_message(request, "report")
            return await pullers.producer_poll(name, link, report, wait_param(request))
        except puller.PullerRefused as exc:
            return puller_answer(exc)

    @app.put("/api/pullers/{name}/producer/files/{file}")
    async def puller_upload(request: Request, name: str, file: str, me: Principal = Depends(current_user)):
        link = puller_link(me)
        length = request.headers.get("content-length")
        try:
            return await pullers.upload(name, link, file, request.stream(),
                                        int(length) if length and length.isdigit() else None)
        except puller.PullerRefused as exc:
            return puller_answer(exc)

    @app.get("/api/pullers/{name}")
    async def puller_info(name: str, me: Principal = Depends(current_user)):
        link = puller_link(me)
        try:
            definition = pullers.definition(name)
            if definition.part(link) is None:
                raise puller.PullerRefused(f"No puller {name}", 404)
            return pullers.info(name)
        except puller.PullerRefused as exc:
            return puller_answer(exc)

    @app.post("/api/pullers/{name}/commands")
    async def puller_command(request: Request, name: str, me: Principal = Depends(current_user)):
        """A consumer's command (an envelope), queued for the producer."""
        link = puller_link(me)
        try:
            pullers.member(name, link, "consumer")
            envelope = await puller_message(request, "command")
            if envelope is None:
                raise puller.PullerRefused("command missing")
            return await pullers.consumer_command(name, link, envelope)
        except puller.PullerRefused as exc:
            return puller_answer(exc)

    @app.get("/api/pullers/{name}/reports")
    async def puller_reports(request: Request, name: str, since: int = 0, me: Principal = Depends(current_user)):
        """The producer's reports after ?since=, waiting up to ?wait= seconds
        for one, with what the relay knows of the puller."""
        link = puller_link(me)
        try:
            return await pullers.consumer_reports(name, link, since, wait_param(request))
        except puller.PullerRefused as exc:
            return puller_answer(exc)

    @app.get("/api/pullers/{name}/files/{file}")
    async def puller_download(request: Request, name: str, file: str, me: Principal = Depends(current_user)):
        link = puller_link(me)
        try:
            path = pullers.download_path(name, link, file)
        except puller.PullerRefused as exc:
            return puller_answer(exc)
        access_log.record("download", me.kind, me.name, request.client.host if request.client else "",
                          f"puller {name}/{file}" + (f" for {me.on_behalf}" if me.on_behalf else ""))
        return FileResponse(path, media_type="application/octet-stream", filename=file)

    @app.delete("/api/pullers/{name}/files/{file}")
    async def puller_taken(name: str, file: str, me: Principal = Depends(current_user)):
        """The consumer has the file whole: it is deleted here."""
        link = puller_link(me)
        try:
            return pullers.taken(name, link, file)
        except puller.PullerRefused as exc:
            return puller_answer(exc)

    @app.get("/pullers", dependencies=[Depends(admin)])
    async def pullers_page(request: Request):
        rows = []
        for name in sorted(settings.pullers):
            info = pullers.info(name)
            info["missing"] = [p for p in [info["producer"]["link"]] + [c["link"] for c in info["consumers"]]
                               if p not in settings.links]
            rows.append(info)
        published = []
        for key, pub in settings.publications.items():
            row = pub.to_dict()
            row.pop("key", None)
            published.append({**row, "instance": key, "has_key": bool(pub.key), "status": publications.status(key),
                              "live": settings.instance(*key.split("/", 1)) is not None,
                              "link_missing": pub.link not in settings.link_targets})
        instances = [i.key for srv in settings.servers.values() for i in srv.instances.values()]
        return _TEMPLATES.TemplateResponse(request, "pullers.html", {
            "pullers": rows, "links": sorted(settings.links), "pullers_file": settings.pullers_file,
            "keep_hours": PULLER_KEEP_HOURS, "max_file_mib": PULLER_FILE_MIB,
            "publications": published, "publications_file": settings.publications_file,
            "instances": [k for k in instances if k not in settings.publications],
            "link_targets": sorted(settings.link_targets), "commands": PUBLISHED_COMMANDS,
            "connections": [{**c.to_dict(), "name": c.name, "key": "", "has_key": bool(c.key),
                             "status": consumers.conn(c.name).status,
                             "link_missing": c.link not in settings.link_targets}
                            for c in settings.connections.values()],
            "connections_file": settings.connections_file})

    @app.post("/api/pullers/save", dependencies=[Depends(admin)])
    async def pullers_save(payload: dict = Body(...)):
        """Create a puller (new: true) or change it."""
        name, new = str(payload.get("name") or "").strip(), bool(payload.get("new"))
        async with pullers_lock:
            if new and name in settings.pullers:
                return refuse(f"A puller named {name} already exists")
            if not new and name not in settings.pullers:
                return refuse(f"No puller {name}", status.HTTP_404_NOT_FOUND)
            try:
                found = parse_puller(name, {k: payload.get(k) for k in
                                            ("producer", "consumers", "keep_hours", "max_file_mib")
                                            if payload.get(k) not in (None, "")})
            except ConfigError as exc:
                return refuse(str(exc))
            unknown = [n for n in [found.producer, *found.consumers] if n not in settings.links]
            if unknown:
                return refuse(f"No incoming link {', '.join(unknown)}: create it on the Users page")
            changed = {**settings.pullers, name: found}
            try:
                await asyncio.to_thread(save_pullers, settings.pullers_file, changed)
            except OSError as exc:
                return refuse(f"Cannot write {settings.pullers_file}: {exc}", 500)
            settings.pullers = changed
            return {"ok": True}

    @app.post("/api/pullers/delete", dependencies=[Depends(admin)])
    async def pullers_delete(payload: dict = Body(...)):
        """A puller goes, with its commands, reports and files."""
        name = str(payload.get("name") or "")
        async with pullers_lock:
            if name not in settings.pullers:
                return refuse(f"No puller {name}", status.HTTP_404_NOT_FOUND)
            changed = {k: v for k, v in settings.pullers.items() if k != name}
            try:
                await asyncio.to_thread(save_pullers, settings.pullers_file, changed)
            except OSError as exc:
                return refuse(f"Cannot write {settings.pullers_file}: {exc}", 500)
            settings.pullers = changed
            pullers.forget(name)
            return {"ok": True}

    # --- instances of this one published on a relay's puller -------------

    @app.post("/api/publications/key", dependencies=[Depends(admin)])
    async def publication_new_key():
        """A new random key, for the publication and its consumers."""
        return {"key": new_key()}

    @app.post("/api/publications/save", dependencies=[Depends(admin)])
    async def publication_save(payload: dict = Body(...)):
        """Publish an instance (new: true) or change its publication; a blank
        key keeps the one saved, remove_key drops it."""
        key, new = str(payload.get("instance") or "").strip(), bool(payload.get("new"))
        async with pullers_lock:
            if new and key in settings.publications:
                return refuse(f"{key} is already published")
            if not new and key not in settings.publications:
                return refuse(f"{key} is not published", status.HTTP_404_NOT_FOUND)
            if not any(key in (i.key for i in srv.instances.values()) for srv in settings.servers.values()):
                return refuse(f"No instance {key}")
            data = {k: payload.get(k) for k in ("link", "puller", "key", "commands")}
            if payload.get("remove_key"):
                data["key"] = ""
            elif not str(data["key"] or "").strip() and not new:
                data["key"] = settings.publications[key].key
            try:
                pub = parse_publication(key, data)
            except ConfigError as exc:
                return refuse(str(exc))
            if pub.link not in settings.link_targets:
                return refuse(f"No link {pub.link}: add the relay on the Links page")
            changed = {**settings.publications, key: pub}
            try:
                await asyncio.to_thread(save_publications, settings.publications_file, changed)
            except OSError as exc:
                return refuse(f"Cannot write {settings.publications_file}: {exc}", 500)
            settings.publications = changed
            publications.reload()
        risky = [a for a in ("start", "stop", "restart") if pub.exposed(a).enabled]
        warning = (f"{', '.join(risky)} exposed without a key: whoever controls the relay can send them"
                   if risky and not pub.key else "")
        return {"ok": True, "warning": warning}

    @app.post("/api/publications/delete", dependencies=[Depends(admin)])
    async def publication_delete(payload: dict = Body(...)):
        key = str(payload.get("instance") or "")
        async with pullers_lock:
            if key not in settings.publications:
                return refuse(f"{key} is not published", status.HTTP_404_NOT_FOUND)
            changed = {k: v for k, v in settings.publications.items() if k != key}
            try:
                await asyncio.to_thread(save_publications, settings.publications_file, changed)
            except OSError as exc:
                return refuse(f"Cannot write {settings.publications_file}: {exc}", 500)
            settings.publications = changed
            publications.reload()
        return {"ok": True}

    # --- puller connections: instances operated through a relay ---------

    def a_connection(name: str):
        try:
            return consumers.conn(name)
        except consumer.ConsumerError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None

    @app.post("/api/connections/save", dependencies=[Depends(admin)])
    async def connection_save(payload: dict = Body(...)):
        """Create a puller connection (new: true) or change it; a blank key
        keeps the one saved, remove_key drops it."""
        name, new = str(payload.get("name") or "").strip(), bool(payload.get("new"))
        async with pullers_lock:
            if new and name in settings.connections:
                return refuse(f"A puller connection named {name} already exists")
            if not new and name not in settings.connections:
                return refuse(f"No puller connection {name}", status.HTTP_404_NOT_FOUND)
            data = {k: payload.get(k) for k in ("link", "puller", "key")}
            if payload.get("remove_key"):
                data["key"] = ""
            elif not str(data["key"] or "").strip() and not new:
                data["key"] = settings.connections[name].key
            try:
                found = parse_connection(name, data)
            except ConfigError as exc:
                return refuse(str(exc))
            if found.link not in settings.link_targets:
                return refuse(f"No link {found.link}: add the relay on the Links page")
            changed = {**settings.connections, name: found}
            try:
                await asyncio.to_thread(save_connections, settings.connections_file, changed)
            except OSError as exc:
                return refuse(f"Cannot write {settings.connections_file}: {exc}", 500)
            settings.connections = changed
            consumers.reload()
        return {"ok": True}

    @app.post("/api/connections/delete", dependencies=[Depends(admin)])
    async def connection_delete(payload: dict = Body(...)):
        """A connection goes; what it received stays on disk until purged."""
        name = str(payload.get("name") or "")
        async with pullers_lock:
            if name not in settings.connections:
                return refuse(f"No puller connection {name}", status.HTTP_404_NOT_FOUND)
            changed = {k: v for k, v in settings.connections.items() if k != name}
            try:
                await asyncio.to_thread(save_connections, settings.connections_file, changed)
            except OSError as exc:
                return refuse(f"Cannot write {settings.connections_file}: {exc}", 500)
            settings.connections = changed
            consumers.reload()
        return {"ok": True}

    @app.get("/pullers/connections/{name}")
    async def connection_page(request: Request, name: str):
        """The instance a puller connection reaches: its state, disks, load,
        commands and jobs, as its reports told them."""
        run = a_connection(name)
        return _TEMPLATES.TemplateResponse(request, "connection.html", {
            "name": name, "connection": run.connection, "commands": PUBLISHED_COMMANDS})

    @app.get("/api/connections/{name}")
    async def connection_json(name: str):
        run = a_connection(name)
        return {"name": name, "puller": run.connection.puller, "link": run.connection.link,
                "has_key": bool(run.connection.key), "status": run.status, "relay": run.relay,
                "latest": run.latest, "disk_history": run.disk_history,
                "jobs": sorted(({k: v for k, v in j.items() if k not in ("lines", "dropped", "next")}
                                for j in run.jobs.values()), key=lambda j: j.get("created") or "", reverse=True),
                "sent": sorted(run.sent.values(), key=lambda c: c["at"], reverse=True)}

    @app.get("/api/connections/{name}/metrics")
    async def connection_metrics(name: str, since: float = 0):
        """The samples received after since: the last hour from memory, older from the files."""
        run = a_connection(name)
        if since >= time.time() - 3600:
            return {"machine": [p for p in run.machine if p["t"] > since],
                    "instance": [p for p in run.instance if p["t"] > since]}
        found = await asyncio.to_thread(run.metrics, since)
        return {"machine": [i["p"] for i in found if i["s"] == "m"],
                "instance": [i["p"] for i in found if i["s"] == "i"]}

    @app.get("/api/connections/{name}/jobs/{job_id}")
    async def connection_job(name: str, job_id: str, since: int = 0):
        try:
            return a_connection(name).job_lines(job_id, since)
        except consumer.ConsumerError as exc:
            return refuse(str(exc), status.HTTP_404_NOT_FOUND)

    @app.post("/api/connections/{name}/commands")
    async def connection_command(name: str, payload: dict = Body(...), me: Principal = Depends(current_user)):
        """A command to the instance there: backup (developer), start, stop and
        restart (every role, as here), stop-job (admin, as here)."""
        run = a_connection(name)
        action = str(payload.get("action") or "")
        params = payload.get("params") or {}
        needed = {"backup": "developer", "stop-job": "admin"}.get(action, "user")
        if action not in (*PUBLISHED_COMMANDS, "stop-job") or not isinstance(params, dict):
            return refuse(f"{action!r} is not a command of a puller")
        if me.kind != "user":
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a user who logs in here sends commands")
        if not me.can(needed):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"The {needed} role is required")
        if action == "backup":
            fields = (run.latest.get("backup_fields") or [])
            params = {f["key"]: params.get(f["key"]) for f in fields if isinstance(f, dict) and f.get("key") in params}
        elif action == "stop-job":
            params = {"job": str(params.get("job") or "")}
        else:
            params = {}
        try:
            return await run.send(action, params, me.name)
        except consumer.ConsumerError as exc:
            return refuse(str(exc), status.HTTP_502_BAD_GATEWAY)

    # --- options of the system ------------------------------------------

    @app.get("/options", dependencies=[Depends(admin)])
    async def options_page(request: Request):
        return _TEMPLATES.TemplateResponse(request, "options.html", {
            "options": settings.options, "options_file": settings.options_file, "machine": settings.machine,
            "font_sizes": SHELL_FONT_SIZES, "idle_hours": TUNNEL_IDLE_HOURS, "sandbox_limits": SANDBOX_MB_LIMITS})

    @app.post("/api/options/save", dependencies=[Depends(admin)])
    async def options_save(payload: dict = Body(...)):
        try:
            options = parse_options(payload)
        except ConfigError as exc:
            return refuse(str(exc))
        try:
            await asyncio.to_thread(save_options, settings.options_file, options)
        except OSError as exc:
            return refuse(f"Cannot write {settings.options_file}: {exc}", 500)
        settings.options = options
        return {"ok": True}

    # --- scheduled actions ----------------------------------------------

    schedules_lock = asyncio.Lock()

    def schedule_view(sch: schedules.Schedule) -> dict:
        try:
            upcoming = [t.isoformat(sep=" ", timespec="minutes") for t in schedules.next_runs(sch.cron)]
        except (ValueError, KeyError):
            upcoming = []
        return {"name": sch.name, "data": schedules.schedule_to_dict(sch), "steps": sch.steps,
                "user": sch.acting_user, "next": upcoming if sch.enabled else [],
                "live": scheduler.instance_of(sch) is not None,
                "runs": scheduler.history.runs(sch.name, jobs)}

    @app.get("/schedules", dependencies=[Depends(admin)])
    async def schedules_page(request: Request):
        targets = {}
        for srv in settings.servers.values():
            plugin = plugins.registry().get(srv.type)
            for inst in srv.instances.values():
                src = inst.from_link
                targets[inst.key] = {
                    "live": srv.active,
                    "type": srv.type,
                    "has_restore": bool(plugin and plugin.has_restore),
                    "backup_fields": [_field_dict(f) for f in plugin.backup_fields()] if plugin else [],
                    "restore_fields": [_field_dict(f) for f in plugin.restore_fields()] if plugin else [],
                    "from_link": src.to_dict() if src else None,
                }
        return _TEMPLATES.TemplateResponse(
            request, "schedules.html",
            {"schedules": [schedule_view(s) for s in scheduler.schedules.values()], "targets": targets,
             "links": list(settings.link_targets), "connections": list(settings.connections),
             "scripts": schedules.list_scripts(settings.scripts_dir),
             "scripts_dir": settings.scripts_dir, "schedules_file": settings.schedules_file,
             "load_error": schedules_error, "default_user": schedules.DEFAULT_USER},
        )

    @app.get("/api/schedules/next", dependencies=[Depends(admin)])
    async def schedules_next(cron: str = ""):
        """The next runs of a crontab expression, for the form."""
        try:
            expr = schedules.check_cron(cron, "cron")
        except ConfigError as exc:
            return refuse(str(exc).removeprefix("cron: "))
        return {"cron": expr, "next": [t.isoformat(sep=" ", timespec="minutes")
                                       for t in schedules.next_runs(expr, 5)]}

    @app.post("/api/schedules/save", dependencies=[Depends(admin)])
    async def schedules_save(payload: dict = Body(...)):
        nonlocal schedules_error
        original = payload.get("original") or None
        name = str(payload.get("name") or "").strip()
        data = dict(payload.get("schedule") or {})
        async with schedules_lock:
            current = scheduler.schedules
            if original is not None and original not in current:
                return refuse(f"Schedule {original} no longer exists", status.HTTP_404_NOT_FOUND)
            if name != original and name in current:
                return refuse(f"A schedule named {name} already exists")
            server, _, role = str(data.get("instance") or "").partition("/")
            srv = settings.servers.get(server)
            if srv is None or role not in srv.instances:
                return refuse(f"No instance {data.get('instance')}")
            instance = srv.instances[role]
            copy = data.get("copy")
            if copy:
                if not instance.plugin.has_restore:
                    return refuse(f"{instance.plugin.label} cannot restore a database: no copy from link")
                # the choices as the instance's plugin asks them
                try:
                    # the checkboxes: the other fields come from the last
                    # backup dialog of the instance there
                    copy["backup_options"] = {f.key: _field_value(f, (copy.get("backup_options") or {}).get(f.key))
                                              for f in instance.plugin.backup_fields() if f.kind == "checkbox"}
                    copy["restore_options"] = {
                        f.key: _field_value(f, (copy.get("restore_options") or {}).get(f.key))
                        for f in instance.plugin.restore_fields()}
                except ActionRefused as exc:
                    return refuse(str(exc))
            try:
                parsed = schedules.parse_schedule(name, data)
            except (ConfigError, TypeError, ValueError, AttributeError) as exc:
                return refuse(str(exc))
            updated = {}
            for key, sch in current.items():
                # an edited schedule keeps its place in the list
                updated[name if key == original else key] = parsed if key == original else sch
            updated.setdefault(name, parsed)
            try:
                await asyncio.to_thread(schedules.save_schedules, settings.schedules_file, updated)
            except OSError as exc:
                return refuse(f"Cannot write {settings.schedules_file}: {exc}", 500)
            if original and original != name:
                scheduler.history.rename(original, name)
            scheduler.schedules = updated
            schedules_error = ""
        return {"ok": True}

    @app.post("/api/schedules/delete", dependencies=[Depends(admin)])
    async def schedules_delete(payload: dict = Body(...)):
        name = str(payload.get("name") or "")
        async with schedules_lock:
            if name not in scheduler.schedules:
                return refuse(f"No schedule {name}", status.HTTP_404_NOT_FOUND)
            updated = {k: v for k, v in scheduler.schedules.items() if k != name}
            try:
                await asyncio.to_thread(schedules.save_schedules, settings.schedules_file, updated)
            except OSError as exc:
                return refuse(f"Cannot write {settings.schedules_file}: {exc}", 500)
            scheduler.schedules = updated
            scheduler.history.keep_only(updated)
        return {"ok": True}

    @app.post("/api/schedules/{name}/run")
    async def schedules_run(name: str, user: Principal = Depends(admin)):
        """Run the schedule now, enabled or not."""
        sch = scheduler.schedules.get(name)
        if sch is None:
            return refuse(f"No schedule {name}", status.HTTP_404_NOT_FOUND)
        job = scheduler.fire(sch, f"manual: {user}")
        if job is None:
            return refuse(scheduler.history.data[name][0]["message"])
        return {"job": job.id}

    # --- the caller's own password --------------------------------------

    def password_user(me: Principal) -> Principal:
        if me.kind != "user":
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Only a user who logs in has an account")
        return me

    @app.get("/account")
    async def account_page(request: Request, me: Principal = Depends(current_user)):
        password_user(me)
        return _TEMPLATES.TemplateResponse(
            request, "account.html",
            {"name": me.name, "role": WORKSPACE_ROLE if me.scoped else me.role, "workspaces": me.workspaces,
             "fixed": me.name in settings.fixed.users},
        )

    @app.post("/api/account/password")
    async def account_password(request: Request, payload: dict = Body(...), me: Principal = Depends(current_user)):
        password_user(me)
        current, password = str(payload.get("current") or ""), str(payload.get("password") or "")
        async with access_lock:
            if me.name in settings.fixed.users:
                return refuse("Your user is set in the main configuration: change its password there")
            if not await asyncio.to_thread(verify_password, current, settings.users.get(me.name, "")):
                return refuse("The current password is wrong")
            if len(password) < _MIN_PASSWORD:
                return refuse(f"The password needs at least {_MIN_PASSWORD} characters")
            web = web_copy()
            web.users[me.name] = await asyncio.to_thread(hash_password, password)
            refused = await store_access(web)
            if refused:
                return refused
            # the new password ends every session of the user: a new one for this browser
            response = JSONResponse({"ok": True})
            set_session_cookie(request, response, sessions.create(me.name, settings.users[me.name]))
            return response

    # added last: the outermost, before every other middleware and route
    app.add_middleware(RefuseBanned)
    return app


def app_from_env() -> FastAPI:
    """uvicorn factory: `uvicorn --factory omniacli.app:app_from_env`."""
    return create_app(load_settings(os.environ.get("OMNIACLI_CONFIG", "omniacli.yaml")))
