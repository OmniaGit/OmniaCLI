# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The MCP interface: monitor the servers, update a test instance, and
describe an instance so that a client can rebuild its development setup.

Served at /mcp (streamable HTTP, stateless, JSON responses) for clients with
a bearer token from auth.tokens, or one an OAuth client got (oauth.py).
Needs the mcp SDK, which needs Python 3.10: without it OmniaCLI runs without
/mcp.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import re
from urllib.parse import urlsplit, urlunsplit

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import apiguard, apiv1, backupcheck, capabilities, instancearchive, ops, pgreport, plugins
from .auth import Principal
from .accesslog import AccessLog
from .auth import ROLES as ACCESS_ROLES
from .auth import Authenticator
from .config import ConfigError, Instance, Settings, server_to_dict
from .customerview import CustomerView, hidden_from_customers
from .jobs import FINISHED, Job, JobFailed, JobManager, filter_jobs
from .logtail import last_lines
from .plugin_api import ActionRefused
from .metrics import Sampler
from .scheduler import AutoUpdater

MAX_WAIT = 600  # seconds a tool may wait for its job
_RECORD = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d+ \d+ (\w+) ")

INSTRUCTIONS = """OmniaCLI deploys services (Odoo and the other types of its plugins) from git.
Each server is one environment, its stage production, test or develop; a
test or develop server names its production (parent), into which its
commits are merged. A production's one instance is its role "production", a
test or develop server's its role "test" (a server of before may hold both).
Naming a production with role "test" reaches its only test server; a test
or develop server with role "production" reaches its production. Read with list_servers,
server_status, read_log, list_jobs, get_job, pending_updates. The only action
is update_test (git pull and the install of a new signed package, what the
server's type does after a pull, restart of the test instance). dev_setup describes an instance (repositories,
branches, commits, backups, and what its type tells) so that you can rebuild
it locally; for the data, download a backup zip with an HTTP GET to the
server's base URL + its path, with the same Authorization: Bearer header.
backup_test makes a fresh backup of a test instance. diagnose_instance tells
in one answer what is wrong with an instance (state, load, log errors, last
jobs, last backup). restart_instance, start_instance, stop_instance,
list_actions and run_action (the type's actions: Pull image, Update modules...),
verify_backup, full_archive and stop_job act; on a production they need an
admin token and confirm=<server name>, which you give only after the user
agreed. update_production backs up first, always. A token bound to a
workspace sees that workspace's servers only. list_links, linked_tools and
call_linked reach the OmniaCLI this one is linked to, with their own tools:
one MCP for every machine. With an admin token, backup backs up any
instance (production too) and list_backups lists an instance's backups, each
with the path to download it; these two and dev_setup also reach the draft
servers (complete ones) with an admin token. read_server gives a
server's whole configuration and add_draft_server adds a server as a draft:
an administrator makes it live from the web interface (Test & activate).
To restore a database from outside as a new instance ("restore the database
X on the server Y creating a new neutralized instance"): upload_backup gives
a URL to PUT the file to (with link=<machine> it is sent on there), then
restore_new_instance, first with dry_run=true: it tells the modules without
code, which you report to the user before restoring with dry_run=false
(template=<name> makes it from another template of the same Odoo series).
Test instances for other agents (admin token; a workspace's token in its
workspace): create_instance makes an instance from a template (first
dry_run=true), and delete_instance deletes only a neutralized copy that
restore_new_instance made new (first dry_run=true, which lists what goes and
what is kept, then confirm=<server name>): a production, restored
neutralized or not, or a test is never deleted here.
To load it again into an instance that exists: restore_into_production
(admin token, confirm=<server name>, neutralize said: true makes a
production a neutralized copy). Then, with a developer
token, copy_production_to_test makes test from it, and switch_test_branch
puts a repository of test on another branch before update_test.
add_repository (admin token, as «Add a repository»; confirm=<server name> on
a production, never a CI token) clones a repository into production and test
of an instance of a workspace, test on test_branch when given.
With an admin token of the machine (never a workspace's, a CI's or one limited
to some servers): create_workspace makes a workspace as the panel's form, and
create_workspace_token a token of that workspace only (its value once), each
first with dry_run=true.
With an admin token of the machine (never a CI's, never a workspace's): hand a
workspace over to its customer's own OmniaCLI (handover_status, then
prepare_handover with confirm=<workspace>: its code, given once, goes to the
customer as a password); on the customer's machine receive_workspace (first
dry_run=true), reception_status, then switch_workspace with
confirm=<workspace>; move an instance to the machine of a link (move_status,
then move_instance step prepare, complete, cancel or delete_copy) and bring it
back (move_back, the same steps), each step with confirm=<server name>.
The protection of this panel, its own state sealed every night on a
destination (admin token of the machine): central_backup_status,
central_backup_configure, central_backup_new_key (its recovery passphrase
comes once: the user keeps it offline), central_backup_confirm_key with the
passphrase typed back, central_backup_run.
Where the backups go off site: instance_destination and
set_instance_destination ("" the server's default; a production's with an
admin token); the machine's default destination (admin token of the machine,
never a CI's): destinations_status, set_default_destination (its key shown
once, or key_saved=true when the user kept it).
The recovery at a minute of a workspace's production: pitr_status (since
when, the days kept, the minutes reachable, the room on its disk),
set_pitr_days (1 to 35, admin token), pitr_enable and pitr_disable (admin
token and confirm=<server name>; off deletes what was kept).
A machine behind NAT managed from a central panel (admin token): on the
machine agent_relay_status, agent_relay_publish (its SSH through a relay, one
of its links) and agent_relay_remove; on the central panel link_relay, the
link's SSH through that relay (the relay's key and the machine's confirmed
by the user, as for any SSH link).
The identities of a linked machine's workspaces carried to this central
panel (admin token): identity_import_status (the dry run, item by item),
identity_import with confirm=<link> (the same hashes and secrets; the
machine unchanged), identity_import_delete with confirm=<link> (the undo),
identity_home with confirm=<link> and on (this panel the home of the
machine's imported workspaces: their people and tokens log in here),
identity_pass with confirm=<link> (the machine's workspaces pass: their
identities live here from now, their login there is off, their secrets
deleted there after 7 days; links: one-time links of a second step, shown
once), identity_return with confirm=<link> (back to the machine within the
7 days, with what changed here) and identity_factor_link with
confirm=<link> and person (a new one-time link of a second step);
identity_reconcile with confirm=<link> (a pass whose answer was lost made
the same on both sides: identity_import_status says it first).
A workspace's token of a machine whose workspaces this panel serves calls
this /mcp as before: its tools are asked of its machine with its scope.
The names of this OmniaCLI (admin token): portal_status, portal_publish
(the customers' portal and the staff's panel, one site and one
certificate: a job), portal_passkeys (the passkeys' domain, their RP ID,
with confirm when passkeys of before would stop working),
portal_panel_second_factor (a user's second step on the staff's panel,
required by default)."""


def _instructions() -> str:
    """The core's instructions, then what each plugin tells of its type."""
    helps = [p.mcp_help.strip() for p in plugins.registry().plugins.values() if p.mcp_help.strip()]
    return "\n\n".join([INSTRUCTIONS, *helps])

# a workspace and a workspace's token made by a token (Carlo, 04/12/2026: an agent drives OmniaCLI with one token per
# workspace): an admin token of the machine only, never a workspace's, a CI's or one limited to some servers
WORKSPACE_ADMIN_TOOLS = frozenset({"create_workspace", "create_workspace_token"})
# the instances of a workspace made from a template and deleted when they are neutralized copies (Carlo, 07/12/2026:
# an IT agent makes test instances for other agents and deletes them when they are done)
INSTANCE_TOOLS = frozenset({"create_instance", "delete_instance"})
# the role an MCP token needs for a tool; the others: any token
TOOL_ROLES = {"update_test": "developer", "backup_test": "developer",
              # a production's backup asks the admin role, never a CI token's (apiguard.production_refusal)
              "backup": "developer",
              "read_server": "admin", "add_draft_server": "admin",
              "restart_instance": "developer", "start_instance": "developer", "stop_instance": "developer",
              "list_actions": "developer", "run_action": "developer", "verify_backup": "developer",
              "full_archive": "developer", "stop_job": "developer",
              # a staging's production is updated as a test (the CI's); a production's asks admin and confirm
              "update_production": "developer",
              # what the REST API does too (README, REST API): the same rules
              "create_staging": "developer", "list_deploys": "developer", "deploy_back": "developer",
              # where the backups go off site (AD-016 §16.1): an instance's by who sets its backups (a production's
              # admin, checked by the pages' code), the machine's default by its admins
              "instance_destination": "developer", "set_instance_destination": "developer",
              # the recovery at a minute of a production: read by its developers; changed by its admins only (production
              # and the pages' code say it, as for a backup)
              **{t: "developer" for t in ("pitr_status", "set_pitr_days", "pitr_enable", "pitr_disable")},
              "destinations_status": "admin", "set_default_destination": "admin",
              "database_report": "developer", "upload_backup": "admin", "restore_new_instance": "admin",
              # a database into an instance's production (an admin's, confirm); production copied to test and the
              # branch of a repository of test (a developer's: they never change production)
              "restore_into_production": "admin", "copy_production_to_test": "developer",
              "switch_test_branch": "developer",
              # «Add a repository»: the dialog's role; it changes production (confirm on one, never a CI token)
              "add_repository": "admin",
              # the handover and the move (AD-008 §9 step 10): the machine's admin tokens, never a CI's
              # (apiguard.machine_refusal)
              "handover_status": "admin", "prepare_handover": "admin", "receive_workspace": "admin",
              "reception_status": "admin", "switch_workspace": "admin", "move_status": "admin",
              "move_instance": "admin", "move_back": "admin",
              # the protection of this panel (AD-017 slice 7): its admins only
              **{t: "admin" for t in ("central_backup_status", "central_backup_configure", "central_backup_new_key",
                                      "central_backup_confirm_key", "central_backup_run")},
              # a machine behind NAT and its central panel (AD-017 §17.6): the machine's admins only
              **{t: "admin" for t in ("agent_relay_status", "agent_relay_publish", "agent_relay_remove",
                                      "link_relay")},
              # a linked machine's identities carried to the central panel (AD-018 slice 1): its admins only
              **{t: "admin" for t in ("identity_import_status", "identity_import", "identity_import_delete",
                                      "identity_home", "identity_pass", "identity_return", "identity_factor_link",
                                      "identity_reconcile")},
              # the destinations of a linked machine kept on the central panel (AD-016 §16.4): its admins only
              "link_destinations_status": "admin", "keep_link_destinations": "admin",
              "link_offsite_copies": "admin", "restore_offsite_copy": "admin",
              # the portal's names and its passkeys' domain (AD-018 slice 3): the machine's admins only
              **{t: "admin" for t in ("portal_status", "portal_publish", "portal_passkeys",
                                      "portal_panel_second_factor")},
              # the detail of a row of the slowest pages, as the table (from the developer up); Odoo's profiler of
              # an instance, the machine's admins only (AD-019, «Dettaglio di una pagina e profilazione»)
              "instance_monitor_page": "developer",
              **{t: "admin" for t in ("profiling_status", "profiling_open", "profiling_close")},
              # a workspace and a workspace's token made by a token (Carlo, 04/12/2026): the machine's admins only
              **{t: "admin" for t in WORKSPACE_ADMIN_TOOLS},
              # an instance from a template and a neutralized copy deleted (Carlo, 07/12/2026: an IT agent's test
              # instances): the role of the page's New instance and Remove, a workspace's token in its workspace
              **{t: "admin" for t in INSTANCE_TOOLS}}
CENTRAL_TOOLS = {"central_backup_status", "central_backup_configure", "central_backup_new_key",
                 "central_backup_confirm_key", "central_backup_run",
                 "agent_relay_status", "agent_relay_publish", "agent_relay_remove", "link_relay",
                 "identity_import_status", "identity_import", "identity_import_delete", "identity_home",
                 "identity_pass", "identity_return", "identity_factor_link", "identity_reconcile",
                 "link_destinations_status", "keep_link_destinations", "link_offsite_copies",
                 "restore_offsite_copy"}
# the tools that change something: a write in the rate limit of a token (apiguard.RateLimiter)
WRITE_TOOLS = {"update_test", "backup_test", "backup", "add_draft_server", "restart_instance", "start_instance",
               "stop_instance", "run_action", "verify_backup", "full_archive", "stop_job", "update_production",
               "upload_backup", "restore_new_instance", "create_staging", "deploy_back",
               "restore_into_production", "copy_production_to_test", "switch_test_branch", "add_repository",
               "prepare_handover", "receive_workspace", "switch_workspace", "move_instance", "move_back",
               "central_backup_configure", "central_backup_new_key", "central_backup_confirm_key", "central_backup_run",
               "agent_relay_publish", "agent_relay_remove", "link_relay", "identity_import", "identity_import_delete",
               "identity_home", "identity_pass", "identity_return", "identity_factor_link", "identity_reconcile",
               "portal_publish",
               "portal_passkeys", "portal_panel_second_factor", "set_instance_destination", "set_default_destination",
               "set_pitr_days", "pitr_enable", "pitr_disable", "profiling_open", "profiling_close",
               "keep_link_destinations", "restore_offsite_copy", *WORKSPACE_ADMIN_TOOLS, *INSTANCE_TOOLS}
# the tools of the machine's tokens only: a workspace's token never reaches them
MACHINE_TOOLS = {"read_server", "add_draft_server", "list_links", "linked_tools", "call_linked",
                 "handover_status", "prepare_handover", "receive_workspace", "reception_status", "switch_workspace",
                 "move_status", "move_instance", "move_back", *CENTRAL_TOOLS,
                 "destinations_status", "set_default_destination",
                 "portal_status", "portal_publish", "portal_passkeys",
                 "portal_panel_second_factor", "profiling_status", "profiling_open", "profiling_close",
                 *WORKSPACE_ADMIN_TOOLS}
# the tools of a move asked of the home of a placed instance, never of the machine it is on (its move is the home's)
HOME_TOOLS = {"move_status", "move_instance", "move_back"}
# the tools a CI's token never uses, whatever its role (apiguard.machine_refusal): not in its list
NOT_FOR_CI = {"handover_status", "prepare_handover", "receive_workspace", "reception_status", "switch_workspace",
              "move_status", "move_instance", "move_back", *CENTRAL_TOOLS, "destinations_status",
              "set_default_destination", "profiling_status", "profiling_open", "profiling_close",
              "list_links", "linked_tools", "call_linked", *WORKSPACE_ADMIN_TOOLS, *INSTANCE_TOOLS}
# the tools that act on a whole workspace or on the machine (a handover, a reception, a switch): never for a token
# limited to some servers, which reaches the move of its own servers only (app.machine_act says why)
NOT_FOR_LIMITED = {"handover_status", "prepare_handover", "receive_workspace", "reception_status", "switch_workspace",
                   *CENTRAL_TOOLS, *WORKSPACE_ADMIN_TOOLS,
                   # a new instance is the whole workspace's (the page's New instance, capabilities.WHOLE_TOOLS)
                   "create_instance"}
# the role of the token of the request being served, for the list of tools,
# and the workspace it is bound to (empty: the machine's)
_ROLE = contextvars.ContextVar("omniacli_mcp_role", default="user")
_SCOPE = contextvars.ContextVar("omniacli_mcp_scope", default="")
# what a token of a person may do (capabilities.Grant, Settings.token_grant), for the list of tools
_GRANT = contextvars.ContextVar("omniacli_mcp_grant", default=None)
# who calls through a link: "link <name> (<user there>)"
_WHO = contextvars.ContextVar("omniacli_mcp_who", default="")
# a token of a workspace hosted here, through the link of its home (AD-014, the delegated scope): its workspace,
# its grant and its CI mark are the contextvars', not a token's of this machine
_DELEGATED = contextvars.ContextVar("omniacli_mcp_delegated", default=False)
_CI = contextvars.ContextVar("omniacli_mcp_ci", default=False)
# such a token marked «only neutralized copies» by its home (UX-019): apiguard.neutralize_refusal
_NEUTRAL = contextvars.ContextVar("omniacli_mcp_neutral", default=False)
# the header a link sends for a token of neutralized copies only: the far side holds it to neutralized copies too
NEUTRAL_HEADER = apiguard.NEUTRAL_HEADER
# a token of this machine limited to some servers (Settings › Users › API and AI assistants › Servers): the tools of
# a whole workspace or of the machine (NOT_FOR_LIMITED) are not in its list
_LIMITED = contextvars.ContextVar("omniacli_mcp_limited", default=False)
# a token of this machine's token page, neither a link, an OAuth grant nor a token carried by a link
_PLAIN = contextvars.ContextVar("omniacli_mcp_plain", default=False)
# the home's scope of that token (placement.scope_decode): its provider's label and its members, for the redaction
_FOUND = contextvars.ContextVar("omniacli_mcp_found", default=None)
# the headers a link sends with who acts through it and the most it may do
_ON_BEHALF = re.compile(r"[A-Za-z0-9._@-]{1,64}")


def _public_url(url: str) -> str:
    """A remote URL without the credentials an https URL may carry."""
    parts = urlsplit(url)
    if parts.scheme in ("http", "https") and (parts.username or parts.password):
        host = parts.hostname or ""
        if parts.port:
            host += f":{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    return url


def _errors_only(lines: list[str]) -> list[str]:
    """The ERROR and CRITICAL records, with their continuation lines
    (tracebacks), as the log page filters them."""
    level, kept = "INFO", []
    for line in lines:
        match = _RECORD.match(line)
        if match:
            level = match.group(1)
        if level in ("ERROR", "CRITICAL"):
            kept.append(line)
    return kept


def _rpc_tools(body: bytes) -> list[str]:
    """The tools a JSON-RPC request calls."""
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return []
    calls = data if isinstance(data, list) else [data]
    return [str(c["params"].get("name")) for c in calls if isinstance(c, dict) and c.get("method") == "tools/call"
            and isinstance(c.get("params"), dict)]


def _refusal(response) -> str:
    """The text of a refusal of the pages' code (a JSONResponse {"error": text})."""
    try:
        data = json.loads(getattr(response, "body", b"") or b"null")
    except ValueError:
        data = None
    return str(data.get("error")) if isinstance(data, dict) and data.get("error") else "Refused"


# the folders of this machine taken out of a text (customerview.py), for a workspace's token
_NO_PATHS = CustomerView(provider="", elsewhere="")


def _job_dict(job: Job, tail: int = 0, view: CustomerView | None = None) -> dict:
    """A job as a tool answers it; view (a workspace's token): its titles, results, errors and lines as its customer
    reads them on the pages (customerview.py), the provider's names and this machine's folders taken out."""
    if view is not None:
        job = view.job(job, lines=bool(tail))
    data = {
        "id": job.id, "title": job.title, "servers": job.servers, "instances": job.instances,
        "status": job.status, "source": job.source, "created": job.created,
        "started": job.started, "finished": job.finished, "error": job.error,
        "result": job.result,
    }
    if tail:
        data["log"] = job.lines[-tail:]
    return data


async def _wait(job: Job, seconds: int) -> None:
    for _ in range(min(max(seconds, 0), MAX_WAIT) * 2):
        if job.status in FINISHED:
            return
        await asyncio.sleep(0.5)


def _rpc_summary(body: bytes) -> str:
    """The JSON-RPC method of an MCP request, with the tool it calls."""
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return ""
    calls = data if isinstance(data, list) else [data]
    found = []
    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get("method"), str):
            continue
        method = call["method"]
        params = call.get("params") if isinstance(call.get("params"), dict) else {}
        if method == "tools/call" and isinstance(params.get("name"), str):
            method += " " + params["name"]
        found.append(method[:100])
    return ", ".join(found)


def _rpc_server(body: bytes) -> str:
    """The server a tools/call names in its arguments ("" when none, or several calls)."""
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return ""
    if not isinstance(data, dict) or not isinstance(data.get("params"), dict):
        return ""
    arguments = data["params"].get("arguments")
    # the tools name it server_name (a few, server)
    server = (arguments.get("server_name") or arguments.get("server")) if isinstance(arguments, dict) else None
    return server[:64] if isinstance(server, str) else ""


def create_mcp(settings: Settings, jobs: JobManager, updater: AutoUpdater, sampler: Sampler,
               authenticator: Authenticator, access_log: AccessLog, add_draft,
               link_call=None, uptime=None, restores: dict | None = None,
               api: dict | None = None) -> tuple[Route, object]:
    """The /mcp route and the session manager to run in the app's lifespan.
    add_draft(name, data): the app's own way to add a draft server;
    link_call(link, user, role, payload): a JSON-RPC payload to the /mcp of
    a linked OmniaCLI, its answer (LookupError: no such link); uptime(key):
    the monitor's view of an instance; restores: the app's upload (a URL to
    PUT a database to) and restore (a new instance from it); api: what MCP
    shares with the REST API (guard: its rate limit and idempotency keys,
    by_hand(instance): a production, not a staging; staging, deploys and
    deploy_back: the app's code of the pages)."""
    server = MCPServer(name="OmniaCLI", instructions=_instructions())
    api = api or {}
    guard = api.get("guard")
    # OAuth (oauth.py): challenge(scope, error) is the WWW-Authenticate of a 401, audience(scope, name)
    # whether a token's name may be used at this MCP URL (an OAuth token is bound to it, RFC 8707)
    oauth = api.get("oauth")
    by_hand = api.get("by_hand") or (lambda inst: inst.role == "production")

    def caller(ctx: Context) -> str:
        """Who calls: the token's name, or "link <name> (<who acts there>)"."""
        # the route checked this very header before the request got here
        _, _, token = (ctx.headers or {}).get("authorization", "").partition(" ")
        return authenticator.token_name(token.strip()) or _WHO.get() or "unknown"

    def source_of(ctx: Context) -> str:
        """The source of a job an MCP call starts: "mcp: token <name>" for a token (its workspace's users
        read its name, CustomerView.who), "mcp: link <name> (…)" for a link."""
        _, _, token = (ctx.headers or {}).get("authorization", "").partition(" ")
        name = authenticator.token_name(token.strip())
        return f"mcp: token {name}" if name else f"mcp: {_WHO.get() or 'unknown'}"

    def role_of(ctx: Context) -> str:
        """The caller's role: its token's, or its link's capped by who acts."""
        _, _, token = (ctx.headers or {}).get("authorization", "").partition(" ")
        name = authenticator.token_name(token.strip())
        return settings.token_role(name) if name else _ROLE.get()

    def allowed(tool: str, role: str) -> bool:
        return ACCESS_ROLES.index(role) >= ACCESS_ROLES.index(TOOL_ROLES.get(tool, "user"))

    def grant_of(ctx: Context | None):
        """What the token of a person may do (capabilities.py): no more than the person now; None: its role."""
        if _DELEGATED.get():
            return _GRANT.get()
        name = token_of(ctx)
        return settings.token_grant(name) if name else None

    def need(ctx: Context, tool: str) -> None:
        role = role_of(ctx)
        if not allowed(tool, role):
            raise ToolError(f"{tool} needs an MCP token with role {TOOL_ROLES[tool]}; this one is {role}")
        # the same check as the pages' and the REST API's (capabilities.refusal)
        why = capabilities.refusal(grant_of(ctx), capabilities.TOOLS.get(tool), whole=tool in capabilities.WHOLE_TOOLS)
        if why is not None:
            raise ToolError(why)

    every_tool = server.list_tools

    async def list_tools():
        """Only the tools the caller's token may use."""
        role, scope, grant = _ROLE.get(), _SCOPE.get(), _GRANT.get()
        return [t for t in await every_tool() if allowed(t.name, role) and not (scope and t.name in MACHINE_TOOLS)
                and not (_CI.get() and t.name in NOT_FOR_CI)
                and not (t.name in WORKSPACE_ADMIN_TOOLS and not _PLAIN.get())
                and not ((_LIMITED.get() or (grant is not None and grant.servers is not None))
                         and t.name in NOT_FOR_LIMITED)
                and not (grant is not None and (grant.lacks(capabilities.TOOLS.get(t.name)) or (
                    grant.servers is not None and t.name in capabilities.WHOLE_TOOLS)))]
    server.list_tools = list_tools

    def scope_of(ctx: Context | None) -> str:
        """The workspace the caller's token is bound to; empty: the machine's
        token, or a link (a link is the machine's)."""
        if ctx is None or _DELEGATED.get():
            return _SCOPE.get()
        _, _, token = (ctx.headers or {}).get("authorization", "").partition(" ")
        name = authenticator.token_name(token.strip())
        return settings.token_workspace(name) if name else ""

    def token_of(ctx: Context | None) -> str | None:
        if ctx is None:
            return None
        _, _, token = (ctx.headers or {}).get("authorization", "").partition(" ")
        return authenticator.token_name(token.strip())

    def ci_of(ctx: Context | None) -> bool:
        """A CI's token: it never acts on a production."""
        if _DELEGATED.get():
            return _CI.get()
        name = token_of(ctx)
        return bool(name) and settings.token_ci(name)

    def sees(ctx: Context | None, server_name: str) -> bool:
        name = token_of(ctx)
        limited = settings.token_servers(name) if name else ()
        if limited and server_name not in limited:
            return False
        grant = grant_of(ctx)
        if grant is not None and not grant.reaches(server_name):
            # a person's token: the person's instances only
            return False
        scope = scope_of(ctx)
        if not scope:
            return True
        ws = settings.workspaces.get(scope)
        return ws is not None and server_name in ws.servers

    def machine_only(ctx: Context, tool: str) -> None:
        if scope_of(ctx):
            raise ToolError(f"{tool} is for a token of the machine; this one is of workspace {scope_of(ctx)}")

    def job_seen(ctx: Context | None, job: Job) -> bool:
        name = token_of(ctx)
        limited = settings.token_servers(name) if name else ()
        if limited and not (job.servers and set(job.servers) <= set(limited)):
            return False
        grant = grant_of(ctx)
        if grant is not None and grant.servers is not None and not (
                job.servers and all(grant.reaches(s) for s in job.servers)):
            return False
        scope = scope_of(ctx)
        if scope and hidden_from_customers(job):
            # the provider's own job on a customer's instance (a move's Prepare, Cancel): not in its lists
            return False
        return not scope or job.workspace == scope or any(sees(ctx, s) for s in job.servers)

    def view_of(ctx: Context | None) -> CustomerView | None:
        """What a workspace's token reads of a job, as its people read it on the pages and through the REST API
        (customerview.py); None for the machine's tokens and its links: they read everything."""
        scope = scope_of(ctx)
        if not scope or api.get("view") is None:
            return None
        return api["view"](scope, _FOUND.get() if _DELEGATED.get() else None, token_of(ctx))

    def job_dict(ctx: Context | None, job: Job, tail: int = 0) -> dict:
        return _job_dict(job, tail, view_of(ctx))

    def instance(name: str, role: str, ctx: Context | None = None, drafts_too: bool = False) -> Instance:
        """An instance of an active server; with drafts_too and an admin
        token of the machine, also of a draft (to rebuild it locally and to
        back it up: never to act on it). A workspace's token reaches the
        workspace's servers only."""
        if not sees(ctx, name) or not all(sees(ctx, other) for other in settings.env_partners(name)):
            # with the servers it may act on through the aliases (Settings.env_partners)
            raise ToolError(f"No active server {name} with a {role} instance")
        drafts = drafts_too and ctx is not None and role_of(ctx) == "admin" and not scope_of(ctx)
        found = settings.instance(name, role, drafts)
        if found is None:
            srv = settings.servers.get(name)
            if drafts and srv is not None and srv.error:
                raise ToolError(f"{name} is a draft saved incomplete: {srv.error}")
            if srv is not None and not srv.active and not drafts:
                raise ToolError(f"{name} is a draft: not live until Test & activate on the web; "
                                "with an admin token dev_setup, backup and list_backups reach it")
            children = [c.name for c in settings.children(name) if c.stage == "test"]
            if srv is not None and role == "test" and len(children) > 1:
                raise ToolError(f"{name} is a production with the test servers {', '.join(children)}: "
                                "name one of them")
            raise ToolError(f"No server {name} with a {role} instance" if drafts
                            else f"No active server {name} with a {role} instance")
        return found

    def described(ctx: Context, inst) -> dict:
        """What the plugin tells of an instance; to a workspace's token no folder of this machine (a compose
        project's folder is its service too), as the REST API and the pages."""
        found = inst.plugin.describe(inst)
        return {k: v for k, v in found.items() if k != "project"} if scope_of(ctx) else found

    def kind_of(inst) -> str:
        """production, test, staging or neutralized_copy (UX-019), as the pages and the REST API say it."""
        if api.get("kind") is not None:
            return api["kind"](inst)
        return "test" if inst.role == "test" else "production"

    def service_of(ctx: Context, inst) -> str | None:
        service = inst.restart.service or None
        return None if scope_of(ctx) and str(service or "").startswith("/") else service

    @server.tool()
    def list_servers(ctx: Context) -> list[dict]:
        """Every configured server: type (odoo...), status (active or draft),
        stage (production, test, develop), parent (the production of a test
        or develop server), children (a production's test and develop
        servers), its instances with what its plugin tells (Odoo: database)
        and how the service is restarted, and the drafts' problems (or a
        missing plugin)."""
        return [
            {
                "name": srv.name, "type": srv.type, "status": srv.status, "incomplete": srv.error,
                "stage": srv.stage, "parent": srv.parent,
                "children": [c.name for c in settings.children(srv.name)],
                "instances": {
                    role: {**described(ctx, i), "restart": i.restart.type,
                           "service": service_of(ctx, i),
                           "repositories": [r.name for r in i.repositories],
                           # production, test, staging or neutralized_copy (UX-019)
                           "kind": kind_of(i)}
                    for role, i in srv.instances.items()
                },
            }
            for srv in settings.servers.values() if sees(ctx, srv.name)
        ]

    @server.tool()
    async def server_status(server_name: str, ctx: Context) -> dict:
        """State of an active server's instances: repositories (branch, last
        commit), whether Odoo runs, CPU and memory, auto update, running job,
        and its last jobs; its stage, parent and children as list_servers."""
        srv = settings.servers.get(server_name)
        if srv is None or not srv.active or not sees(ctx, server_name):
            raise ToolError(f"No active server {server_name}")
        result = {"stage": srv.stage, "parent": srv.parent,
                  "children": [c.name for c in settings.children(srv.name)]}
        for role, inst in srv.instances.items():
            repos = await asyncio.gather(*(ops.repository_status(r) for r in inst.repositories))
            series = sampler.series(inst.key)
            odoo = None
            if inst.restart.type == "process":
                pid = ops.managed_pid(inst)
                odoo = {"started_by": "OmniaCLI", "running": pid is not None, "pid": pid}
            result[role] = {
                **described(ctx, inst),
                "repositories": {r.name: s for r, s in zip(inst.repositories, repos)},
                "odoo": odoo or {"started_by": " ".join(p for p in (inst.restart.type, service_of(ctx, inst)) if p)},
                "load": series[-1] if series else None,
                "load_measured_on": sampler.source.get(inst.key),
                "auto_update": {"enabled": inst.auto_update.enabled,
                                "window": inst.auto_update.window_label(),
                                "last_check": updater.state.get(inst.key)},
                "job_running": jobs.is_busy(inst.key),
            }
            if scope_of(ctx):
                # a working copy that is not there says its folder: a workspace's token reads …/<its last part>
                result[role] = _NO_PATHS.data(result[role])
        result["last_jobs"] = [job_dict(ctx, j) for j in filter_jobs(jobs.recent(len(jobs.jobs)), server_name)
                               if job_seen(ctx, j)][:5]
        return result

    @server.tool()
    async def pending_updates(server_name: str, ctx: Context, role: str = "test") -> dict:
        """Commits on the remotes not yet pulled, per repository (runs git fetch),
        and "package <name> <version>": 1 when a newer signed package is published."""
        try:
            return await ops.pending_updates(instance(server_name, role, ctx))
        except JobFailed as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def read_log(server_name: str, ctx: Context, role: str = "test", lines: int = 200,
                       errors_only: bool = False) -> dict:
        """The last lines of an instance's Odoo log; errors_only keeps the
        ERROR and CRITICAL records with their tracebacks."""
        need(ctx, "read_log")
        inst = instance(server_name, role, ctx)
        return await log_lines(inst, lines, errors_only)

    async def log_lines(inst: Instance, lines: int, errors_only: bool) -> dict:
        count = min(max(lines, 1), 5000)
        # read more when filtering, so that errors_only still finds some
        wanted = count * (10 if errors_only else 1)
        if inst.log_file is None:
            try:
                read = (await ops.compose_log(inst, None, min(wanted, 10000)))["lines"]
            except ops.LogUnavailable as exc:
                raise ToolError(f"Cannot read {inst.log_label}: {exc}") from exc
        else:
            try:
                read, _, _ = await asyncio.to_thread(last_lines, inst.log_file, wanted)
            except OSError as exc:
                raise ToolError(f"Cannot read {inst.log_file}: {exc.strerror}") from exc
        if errors_only:
            read = _errors_only(read)
        return {"log_file": inst.log_label, "lines": read[-count:]}

    @server.tool()
    def list_jobs(ctx: Context, server_name: str = "", query: str = "", limit: int = 20) -> list[dict]:
        """The last jobs, newest first, of a server and/or containing every
        word of query (title, started by, error, server/role)."""
        found = [j for j in filter_jobs(jobs.recent(len(jobs.jobs)), server_name, query) if job_seen(ctx, j)]
        return [job_dict(ctx, j) for j in found[:min(max(limit, 1), 200)]]

    @server.tool()
    def get_job(job_id: str, ctx: Context, tail: int = 200) -> dict:
        """A job with the last lines of its log."""
        job = jobs.get(job_id)
        if job is None or not job_seen(ctx, job):
            raise ToolError(f"No job {job_id}")
        return job_dict(ctx, job, tail=min(max(tail, 1), 5000))

    @server.tool()
    def job_log(job_id: str, ctx: Context, offset: int = 0, limit: int = 1000) -> dict:
        """The lines of a job's log from offset (the REST API's /jobs/{id}/log):
        call it again with next_offset until finished is true."""
        job = jobs.get(job_id)
        if job is None or not job_seen(ctx, job):
            raise ToolError(f"No job {job_id}")
        start = max(offset, 0)
        view = view_of(ctx)
        lines = view.job(job).lines if view is not None else job.lines
        given = lines[start:start + min(max(limit, 1), 5000)]
        return {"job": job.id, "status": job.status, "offset": start, "next_offset": start + len(given),
                "finished": job.status in FINISHED and start + len(given) >= len(lines), "lines": given}

    @server.tool()
    async def update_test(server_name: str, ctx: Context, wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """Update the test instance: git pull of every repository and the
        install of a new published package, update of the changed modules, restart. Waits up to wait_seconds (max 600) for
        the job; follow it with get_job otherwise. idempotency_key: the same
        key with the same arguments within 24 hours answers the same job."""
        need(ctx, "update_test")
        inst = instance(server_name, "test", ctx)

        async def run():
            job = jobs.submit(f"Git pull and restart {inst.key}", [inst.key], source_of(ctx),
                              lambda job: ops.pull_restart(
                                  job, inst, backup_folder=settings.backup_dir / inst.server / inst.role))
            await _wait(job, wait_seconds)
            return job_dict(ctx, job, tail=50)
        return await once(ctx, "update_test", idempotency_key, {"server_name": server_name}, run)

    def backup_options(inst: Instance, options: dict | None) -> dict:
        """options checked against the plugin's backup_fields: a checkbox
        true or false, a number a number, a checklist a list of strings
        (left out: the ticks of the instance's last backup dialog), a text a
        string."""
        fields = {f.key: f for f in inst.plugin.backup_fields()}
        unknown = sorted(set(options or {}) - set(fields))
        if unknown:
            raise ToolError(f"unknown backup options {', '.join(unknown)}; "
                            f"{inst.plugin.label} has: {', '.join(fields) or 'none'}")
        out = {}
        for k, v in (options or {}).items():
            kind = fields[k].kind
            if kind == "checkbox" and not isinstance(v, bool):
                raise ToolError(f"backup option {k}: true or false")
            if kind == "number" and (isinstance(v, bool) or not isinstance(v, (int, float))):
                raise ToolError(f"backup option {k}: a number")
            if kind == "checklist" and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
                raise ToolError(f"backup option {k}: a list of strings")
            out[k] = v if kind in ("checkbox", "number", "checklist") else str(v)
        return out

    async def backup_job(inst: Instance, ctx: Context, wait_seconds: int, options: dict | None) -> dict:
        chosen = backup_options(inst, options)

        async def action(job):
            dest = await ops.backup(job, inst, settings.backup_dir, chosen)
            job.result = {"file": dest.name, "size": dest.stat().st_size,
                          "download": f"/backups/{inst.server}/{inst.role}/{dest.name}"}
        flags = [k for k, v in chosen.items() if v is True]
        job = jobs.submit(f"Backup {inst.key}" + (f" ({', '.join(flags)})" if flags else ""), [inst.key],
                          source_of(ctx), action)
        await _wait(job, wait_seconds)
        return job_dict(ctx, job, tail=20)

    def backups_of(inst: Instance, limit: int) -> list[dict]:
        """The instance's backup zips, newest first, with their download path."""
        folder = settings.backup_dir / inst.server / inst.role
        found = sorted(folder.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True) \
            if folder.is_dir() else []
        return [{"file": p.name, "size": p.stat().st_size, "time": int(p.stat().st_mtime),
                 "download": f"/backups/{inst.server}/{inst.role}/{p.name}"} for p in found[:limit]]

    @server.tool()
    async def backup_test(server_name: str, ctx: Context, wait_seconds: int = 0,
                          options: dict | None = None, idempotency_key: str = "") -> dict:
        """Back up the database and filestore of a test instance; the result
        gives the path to download the zip (GET with the same bearer token).
        options: the plugin's backup choices, Odoo {"no_filestore": true}
        for the database only, {"no_binaries": true} with the binary
        columns emptied (those ticked in the instance's last backup dialog,
        or "binary_columns": ["table.column", ...])."""
        need(ctx, "backup_test")
        inst = instance(server_name, "test", ctx)
        return await once(ctx, "backup_test", idempotency_key, {"server_name": server_name, "options": options},
                          lambda: backup_job(inst, ctx, wait_seconds, options))

    @server.tool()
    async def backup(server_name: str, role: str, ctx: Context, wait_seconds: int = 0,
                     options: dict | None = None, idempotency_key: str = "") -> dict:
        """Back up the database and filestore of an instance, a test or a
        staging (developer token), a production (admin token, never a CI's;
        no confirm: a backup does not change it). Waits up to wait_seconds (max 600); the finished
        job's result gives the path to download the zip: an HTTP GET to the
        server's base URL + that path, with the same Authorization: Bearer
        header. options: the plugin's backup choices, Odoo
        {"no_filestore": true} for the database only, {"no_binaries": true}
        with the binary columns emptied (those ticked in the instance's last
        backup dialog, or "binary_columns": ["table.column", ...])."""
        need(ctx, "backup")
        inst = instance(server_name, role, ctx, drafts_too=True)
        production(ctx, "backup", inst, "", confirm_needed=False)
        return await once(ctx, "backup", idempotency_key,
                          {"server_name": server_name, "role": role, "options": options},
                          lambda: backup_job(inst, ctx, wait_seconds, options))

    @server.tool()
    async def list_backups(server_name: str, role: str, ctx: Context, limit: int = 20) -> list[dict]:
        """An instance's backups, newest first: file, size,
        time (Unix) and the path to download it (HTTP GET to the server's base
        URL + that path, with the same Authorization: Bearer header); places, where each one is (this machine, the
        destinations off site: AD-016), and the backups only off site (here false, no download)."""
        need(ctx, "list_backups")
        inst = instance(server_name, role, ctx, drafts_too=True)
        size = min(max(limit, 1), 200)
        rows = backups_of(inst, size)
        if api.get("places") is None:
            return rows
        return (await api["places"](None, as_principal(ctx), inst, rows))[:size]

    @server.tool()
    def read_server(server_name: str, ctx: Context) -> dict:
        """(admin token) The whole configuration of a server, active or
        draft, as the web form saves it: status, type, and per instance (production,
        test) database, odoo_config, log_file, venv_bin, restart, repositories,
        auto_update, update_modules, odoo_bin, run_as, http_port, domain. A draft saved
        incomplete has error, which says what is missing."""
        need(ctx, "read_server")
        machine_only(ctx, "read_server")
        srv = settings.servers.get(server_name)
        if srv is None:
            raise ToolError(f"No server {server_name}")
        data = {"name": srv.name, **server_to_dict(srv),
                # what each instance is (UX-019): production, test, staging or neutralized_copy
                "kinds": {role: kind_of(i) for role, i in srv.instances.items()}}
        if srv.error:
            data["error"] = srv.error
        return data

    @server.tool()
    async def add_draft_server(server_name: str, ctx: Context, production: dict | None = None,
                               test: dict | None = None, stage: str = "", parent: str = "") -> dict:
        """(admin token) Add a new server as a draft: it is not live, has no
        actions and no auto update until an administrator runs Test & activate
        on the web interface. One environment: a production gives production,
        a test or develop server gives test, its stage ("test" when left out,
        or "develop") and parent (its production's server name). production
        and test take the fields read_server gives. A draft may be saved
        incomplete: then the answer has error, which says what to fix on the
        web form."""
        need(ctx, "add_draft_server")
        machine_only(ctx, "add_draft_server")
        # a production and a test together: a server of both, as before (merge of 07/12/2026)
        data = {role: value for role, value in (("production", production), ("test", test)) if value}
        if not data:
            raise ToolError("Give production or test")
        if production and (stage not in ("", "production") or parent):
            raise ToolError("A production has no parent, and its stage is production")
        if test and not production:
            data["stage"] = stage or "test"
            if parent:
                data["parent"] = parent
        try:
            srv = await add_draft(server_name, data)
        except ConfigError as exc:
            raise ToolError(str(exc)) from exc
        result = {"name": srv.name, **server_to_dict(srv)}
        if srv.error:
            result["error"] = srv.error
        return result

    @server.tool()
    async def dev_setup(server_name: str, ctx: Context, role: str = "test") -> dict:
        """What is needed to rebuild an instance locally: every repository
        (remote URL, branch, commit), the backups, and what the server's type
        tells (Odoo: Odoo and Python versions, the addons_path as repository
        folders, the Odoo config options without secrets nor server paths).
        Of an active server; with an admin token, of a draft too."""
        inst = instance(server_name, role, ctx, drafts_too=True)
        repos = []
        for repo in inst.repositories:
            _, url = await ops.capture(["git", "remote", "get-url", repo.remote], cwd=repo.path)
            _, commit = await ops.capture(["git", "rev-parse", "HEAD"], cwd=repo.path)
            repos.append({
                "name": repo.name, "url": _public_url(url), "remote": repo.remote,
                "branch": repo.branch, "commit": commit,
                "requirements": sorted(p.name for p in repo.path.glob("requirements*.txt")),
            })
        # the type's part; it may add to the repositories
        own = await inst.plugin.dev_setup(inst, repos)
        return {"server": inst.server, "role": role, "type": inst.type, **own,
                "repositories": repos, "backups": backups_of(inst, 10)}

    # --- the linked OmniaCLI: one MCP for every machine --------------------

    async def linked(ctx: Context, link: str, method: str, params: dict) -> dict:
        """A JSON-RPC call to the /mcp of a linked OmniaCLI, through its link,
        as this token (its role caps the link's there)."""
        machine_only(ctx, "a linked OmniaCLI")
        # the link carries the role only: on the far side a CI token would be an admin's, its refusals lost
        if ci_of(ctx):
            raise ToolError("A CI token reaches no linked OmniaCLI")
        if link_call is None:
            raise ToolError("This OmniaCLI reaches no linked one")
        user = re.sub(r"[^A-Za-z0-9._@-]", "-", f"mcp-{caller(ctx)}")[:64]
        try:
            # the far side refuses too (NEUTRAL_HEADER): whatever path is missed here
            return await link_call(link, user, role_of(ctx), {"jsonrpc": "2.0", "id": 1, "method": method,
                                                              "params": params},
                                   **({"neutral": True} if restricted(ctx) else {}))
        except LookupError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def list_links(ctx: Context) -> list[dict]:
        """The other OmniaCLI this one is linked to: call their tools with
        linked_tools and call_linked, as if they were here."""
        machine_only(ctx, "list_links")
        if ci_of(ctx):
            raise ToolError("A CI token reaches no linked OmniaCLI")
        return [{"name": t.name, "url": t.url} for t in settings.link_targets.values()]

    @server.tool()
    async def linked_tools(link: str, ctx: Context) -> list[dict]:
        """The tools of a linked OmniaCLI for this token (its role caps the
        link's there): name, what it does, its arguments."""
        answer = await linked(ctx, link, "tools/list", {})
        if "error" in answer:
            raise ToolError(f"{link}: {answer['error'].get('message', answer['error'])}")
        return [{"name": t.get("name"), "description": (t.get("description") or "").split("\n\n")[0],
                 "arguments": sorted((t.get("inputSchema") or {}).get("properties") or {})}
                for t in (answer.get("result") or {}).get("tools") or []]

    @server.tool()
    async def call_linked(link: str, tool: str, ctx: Context,
                          arguments: dict | None = None) -> dict | list | str | int | float | bool | None:
        """Call a tool of a linked OmniaCLI (see linked_tools) with its
        arguments: list_servers, diagnose_instance, restart_instance... there,
        with the same rules (a production asks confirm=<server name>)."""
        # the machine there sees the link, not this token: a token of neutralized copies only (UX-019) is held here
        # to it, whatever tool takes neutralize (restore_new_instance and any restore into an instance)
        if restricted(ctx):
            if tool == "call_linked":
                refuse_neutral(ctx, "call_linked", "of another call_linked")
            # what the far side would read as false ("false", 0, "no", "off"): only absent or true passes
            if (arguments or {}).get("neutralize", True) is not True:
                refuse_neutral(ctx, tool, "with neutralize not true")
        answer = await linked(ctx, link, "tools/call", {"name": tool, "arguments": arguments or {}})
        if "error" in answer:
            raise ToolError(f"{link}: {answer['error'].get('message', answer['error'])}")
        result = answer.get("result") or {}
        text = " ".join(c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict))
        if result.get("isError"):
            raise ToolError(f"{link}: {text}")
        content = result.get("structuredContent")
        if isinstance(content, dict):
            return content["result"] if set(content) == {"result"} else content
        try:
            return json.loads(text)
        except ValueError:
            return text

    # --- acting on an instance: production asks an admin's token and its name typed

    def acting(ctx: Context, tool: str, server_name: str, role: str, confirm: str) -> Instance:
        """The instance a tool acts on, for this token: a test's needs a
        developer, a production's an admin and confirm = the server's name,
        as the web interface has its name typed."""
        need(ctx, tool)
        inst = instance(server_name, role, ctx)
        production(ctx, tool, inst, confirm)
        return inst

    def production(ctx: Context, tool: str, inst: Instance, confirm: str, confirm_needed: bool = True) -> None:
        """A production is updated by hand only (apiguard.production_refusal, as the REST API): an admin
        token with confirm = its name, never a CI's token; a staging is not one."""
        refused = apiguard.production_refusal(by_hand(inst), inst.server, role_of(ctx), ci_of(ctx), confirm or "",
                                              tool, confirm_needed)
        if refused is not None:
            raise ToolError(f"{refused.code}: {refused.message}")

    async def once(ctx: Context, tool: str, key: str, arguments: dict, run, keep=None, whole: bool = False) -> dict:
        """A tool that starts a job, with its idempotency_key: the same key with the same arguments
        within 24 hours answers the job of the first call (shared with the REST API's keys). keep(answer): what
        is kept of an answer that is not a job's (a secret it gives once taken out), answered again as it is."""
        if not key or guard is None:
            return await run()
        refused = guard.idempotency.check_key(key)
        if refused is not None:
            raise ToolError(f"{refused.code}: {refused.message}")
        who = token_of(ctx) or caller(ctx)
        print_ = apiguard.fingerprint("MCP", tool, {k: v for k, v in arguments.items() if k != "wait_seconds"})
        async with guard.idempotency.lock(who, key):
            try:
                before = guard.idempotency.lookup(who, key, print_, apiguard.token_holder(settings, who))
            except apiguard.ApiError as exc:
                raise ToolError(f"{exc.code}: {exc.message}") from None
            if before is not None:
                job = jobs.get(str((before["body"] or {}).get("id") or ""))
                if whole:
                    # an answer with its job inside (create_instance, delete_instance): the same shape again
                    kept = {k: v for k, v in (before["body"] or {}).items() if k != "id"}
                    return {**kept, "job": job_dict(ctx, job, tail=30) if job is not None else None}
                return job_dict(ctx, job, tail=30) if job is not None else before["body"]
            answer = await run()
            guard.idempotency.remember(who, key, print_, 200, keep(answer) if keep else {"id": answer.get("id")},
                                       apiguard.token_holder(settings, who))
            return answer

    async def submit(ctx: Context, title: str, inst: Instance, action, wait_seconds: int) -> dict:
        job = jobs.submit(title, [inst.key], source_of(ctx), action)
        await _wait(job, wait_seconds)
        return job_dict(ctx, job, tail=30)

    @server.tool()
    async def diagnose_instance(server_name: str, ctx: Context, role: str = "production") -> dict:
        """Everything to tell what is wrong with an instance, in one answer:
        whether it runs, whether it answers (the monitor: since when, uptime
        of the last day), CPU and memory, the ERROR records of its log (the
        last 30, with tracebacks), its last jobs (a failed one with its error
        and the end of its log), its last backup and the last restore tried."""
        inst = instance(server_name, role, ctx)
        try:
            state = await ops.service_state(inst) if inst.restart.type != "process" else (
                "running" if ops.managed_pid(inst) else "stopped")
        except Exception as exc:  # noqa: BLE001 - said, not fatal: the rest still helps
            state = f"unknown ({exc})"
        try:
            errors = (await log_lines(inst, 30, True))["lines"]
        except ToolError as exc:
            errors = [str(exc)]
        recent = [j for j in filter_jobs(jobs.recent(len(jobs.jobs)), server_name)
                  if inst.key in j.instances and job_seen(ctx, j)][:5]
        series = sampler.series(inst.key)
        folder = settings.backup_dir / inst.server / inst.role
        backups = backups_of(inst, 1)
        checked = backupcheck.load(folder)
        verified = [{"file": n, **backupcheck.public(e["verified"])} for n, e in checked.items() if (e or {}).get("verified")]
        return {
            "server": inst.server, "role": inst.role, "type": inst.type, "state": state,
            "load": series[-1] if series else None, "job_running": jobs.is_busy(inst.key),
            "reachable": uptime(inst.key) if uptime else None,
            "log_errors": errors,
            "last_jobs": [job_dict(ctx, j, tail=15 if j.status == "failed" else 0) for j in recent],
            "last_backup": backups[0] if backups else None,
            "last_restore_tried": max(verified, key=lambda v: v.get("time") or "") if verified else None,
        }

    @server.tool()
    async def restart_instance(server_name: str, role: str, ctx: Context, confirm: str = "",
                               wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """Restart an instance (whoever is connected loses the connection for
        a few seconds). A production's: an admin token and confirm=<server name>. A token marked CI never acts on a production. idempotency_key:
        the same key with the same arguments within 24 hours answers the same job."""
        inst = acting(ctx, "restart_instance", server_name, role, confirm)
        return await once(ctx, "restart_instance", idempotency_key, {"server_name": server_name, "role": role},
                          lambda: submit(ctx, f"Restart {inst.key}", inst, lambda job: ops.restart(job, inst),
                                         wait_seconds))

    @server.tool()
    async def start_instance(server_name: str, role: str, ctx: Context, confirm: str = "",
                             wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """Start a stopped instance. A production's: an admin token and confirm=<server name>. A token marked CI never acts on a production. idempotency_key:
        the same key with the same arguments within 24 hours answers the same job."""
        inst = acting(ctx, "start_instance", server_name, role, confirm)
        return await once(ctx, "start_instance", idempotency_key, {"server_name": server_name, "role": role},
                          lambda: submit(ctx, f"Start {inst.key}", inst, lambda job: ops.start(job, inst),
                                         wait_seconds))

    @server.tool()
    async def stop_instance(server_name: str, role: str, ctx: Context, confirm: str = "",
                            wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """Stop an instance: it stays stopped, also for the auto update, until
        start_instance. A production's: an admin token and confirm=<server name>. A token marked CI never acts on a production. idempotency_key:
        the same key with the same arguments within 24 hours answers the same job."""
        inst = acting(ctx, "stop_instance", server_name, role, confirm)
        return await once(ctx, "stop_instance", idempotency_key, {"server_name": server_name, "role": role},
                          lambda: submit(ctx, f"Stop {inst.key}", inst, lambda job: ops.stop(job, inst),
                                         wait_seconds))

    @server.tool()
    async def update_production(server_name: str, ctx: Context, confirm: str = "", wait_seconds: int = 0,
                                idempotency_key: str = "") -> dict:
        """Update the production instance of a server as update_test does a test:
        first a backup (always, whatever the instance's setting), then git pull
        of its repositories, the changed modules updated, a restart. A
        production is updated by hand only: an admin token and
        confirm=<server name>, never a CI token. A staging (its production is
        a copy) is updated with a developer token, no confirm: what a CI does."""
        inst = acting(ctx, "update_production", server_name, "production", confirm)

        async def action(job):
            job.log("--- a backup first")
            made = await ops.backup(job, inst, settings.backup_dir)
            job.log(f"Backup {made.name}")
            await ops.pull_restart(job, inst)
        return await once(ctx, "update_production", idempotency_key, {"server_name": server_name},
                          lambda: submit(ctx, f"Backup, git pull and restart {inst.key}", inst, action, wait_seconds))

    def as_principal(ctx: Context) -> Principal:
        """The token as the pages' code takes who acts."""
        scope = scope_of(ctx)
        return Principal(caller(ctx), role_of(ctx), "token", workspaces=((scope, role_of(ctx)),) if scope else (),
                         scoped=bool(scope), neutralized_only=_NEUTRAL.get())

    def restricted(ctx: Context) -> bool:
        """A caller of neutralized copies only (UX-019): a token of this machine marked so, or one carried so by its
        home's scope or by the header of a link (NEUTRAL_HEADER)."""
        return apiguard.neutralize_required(settings, as_principal(ctx))

    def refuse_neutral(ctx: Context, action: str, why: str) -> None:
        """The refusal of a caller of neutralized copies only: 403 neutralized_only in the error, in the access log."""
        who = as_principal(ctx)
        request = getattr(ctx.request_context, "request", None)
        ip = (getattr(getattr(request, "client", None), "host", "") or "") if request is not None else ""
        access_log.record("action", "token", who.name, ip, f"refused, neutralized copies only: {action} {why}"[:300],
                          status=403)
        raise ToolError(f"neutralized_only: The token {who.name} makes neutralized copies only: {action} {why} is "
                        "refused")

    def need_neutralized(ctx: Context, neutralize: bool, action: str) -> None:
        """A token of neutralized copies only (UX-019) that asked action with neutralize=false: refused (403,
        neutralized_only), in the access log. Every tool that makes or loads an instance from a backup or a link's
        copy calls it first (apiguard.neutralize_required is the rule)."""
        who = as_principal(ctx)
        refused = apiguard.neutralize_refusal(settings, who, neutralize, action)
        if refused is None:
            return
        request = getattr(ctx.request_context, "request", None)
        ip = (getattr(getattr(request, "client", None), "host", "") or "") if request is not None else ""
        access_log.record("action", "token", who.name, ip, f"refused, neutralized copies only: {action} with "
                          "neutralize=false", status=refused.status)
        raise ToolError(f"{refused.code}: {refused.message}")

    @server.tool()
    async def create_staging(server_name: str, ctx: Context, wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """(developer token) A new staging of a production of a workspace,
        beside it: the same template, a backup of the production made now
        restored neutralized, its mail caught, its test stopped. It does not
        change the production: a CI token may make one. The answer has the
        job and server, the staging's name (then update_production,
        restart_instance... on it). idempotency_key: the same key within 24
        hours answers the same job."""
        need(ctx, "create_staging")
        if api.get("staging") is None:
            raise ToolError("This OmniaCLI makes no staging through MCP")
        instance(server_name, "production", ctx)

        async def run():
            found = await api["staging"](server_name, as_principal(ctx), source=source_of(ctx))
            if not isinstance(found, dict):
                raise ToolError(_refusal(found))
            job = jobs.get(found["job"])
            await _wait(job, wait_seconds)
            return {**job_dict(ctx, job, tail=30), "server": found["server"]}
        return await once(ctx, "create_staging", idempotency_key, {"server_name": server_name}, run)

    @server.tool()
    async def list_deploys(server_name: str, role: str, ctx: Context, limit: int = 20) -> dict:
        """(developer token) The deploys of an instance, newest first: each job
        that moved its code, with each repository's commit before and after,
        who started it, its outcome; current marks the one the code is at.
        Give an id to deploy_back to go back to it."""
        need(ctx, "list_deploys")
        inst = instance(server_name, role, ctx)
        if api.get("deploys") is None:
            raise ToolError("This OmniaCLI lists no deploys through MCP")
        found = await api["deploys"](inst, scope_of(ctx))
        return {"ci": found["ci"], "deploys": [
            {**{k: r.get(k) for k in ("id", "kind", "started", "finished", "by", "outcome", "current", "error")},
             "repositories": [{k: x.get(k) for k in ("name", "branch", "before", "after", "subject")}
                              for x in r.get("repositories") or []]}
            for r in found["deploys"][:min(max(limit, 1), 100)]]}

    @server.tool()
    async def deploy_back(server_name: str, role: str, deploy_id: str, ctx: Context, confirm: str = "",
                          pause: bool = False, wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """(developer token) Back to a deploy of list_deploys (the pages' «Back to
        this deploy»): a backup first, each repository at that deploy's commit
        on its branch, the changed modules updated, a restart; the database is
        not taken back. pause: switch the instance's CI off first, so a push
        does not deploy the branch's head again. A production's: an admin
        token and confirm=<server name>, never a CI token."""
        inst = acting(ctx, "deploy_back", server_name, role, confirm)
        if api.get("deploy_back") is None:
            raise ToolError("This OmniaCLI goes back to no deploy through MCP")

        async def run():
            found = await api["deploy_back"](inst, deploy_id, as_principal(ctx), pause, source_of(ctx))
            if not isinstance(found, Job):
                raise ToolError(_refusal(found))
            await _wait(found, wait_seconds)
            return job_dict(ctx, found, tail=30)
        return await once(ctx, "deploy_back", idempotency_key,
                          {"server_name": server_name, "role": role, "deploy_id": deploy_id, "pause": pause}, run)

    # --- the handover of a workspace and the move of an instance (AD-008 §9 step 10): the REST API's code
    # (app.machine_act, the pages' code with apiguard.machine_refusal first), the same answers and refusals

    async def machine(ctx: Context, op: str, wait_seconds: int = 0, **given) -> dict:
        """A step of a handover or a move: its answer, a job's as get_job gives it (with what else it said)."""
        if api.get("machine") is None:
            raise ToolError("This OmniaCLI hands over and moves nothing through MCP")
        code, data = await api["machine"](op, as_principal(ctx), source_of(ctx), **given)
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        job = jobs.get(str(data.get("job") or "")) if data.get("job") else None
        if job is None:
            return data
        await _wait(job, wait_seconds)
        return {**job_dict(ctx, job, tail=30), **{k: v for k, v in data.items() if k not in ("job", "id")},
                **({"handover_id": data["id"]} if data.get("id") else {})}

    @server.tool()
    async def handover_status(workspace: str, ctx: Context) -> dict:
        """(admin token of the machine) The handover of a workspace to its
        customer's own OmniaCLI, as its dialog says it: each instance with its
        sizes or why it cannot pass, the people and what does not pass, and the
        handover under way (phase, expiry, claim). Then prepare_handover."""
        return await machine(ctx, "handover_status", workspace=workspace)

    @server.tool()
    async def prepare_handover(workspace: str, instances: list[str], ctx: Context, confirm: str = "",
                               idempotency_key: str = "") -> dict:
        """(admin token of the machine, never a CI's) Prepare the handover of
        a workspace to the customer's own OmniaCLI: instances are the servers
        that pass (handover_status lists them), confirm=<workspace name>, given
        only after the user agreed. Nothing stops here. The answer has the
        code ONCE: give it to the user to send to the customer as a password
        (never in a chat log of others); the customer receives it on its
        machine with receive_workspace. idempotency_key: a repeated call
        answers the handover again with code null."""
        return await once(ctx, "prepare_handover", idempotency_key, {"workspace": workspace, "instances": instances},
                          lambda: machine(ctx, "prepare_handover", workspace=workspace, confirm=confirm,
                                          body={"instances": list(instances)}),
                          keep=lambda answer: {**answer, "code": None})

    @server.tool()
    async def receive_workspace(code: str, ctx: Context, dry_run: bool = True, name: str = "",
                                disk_gb: int | None = None, wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """(admin token of the customer's machine, never a CI's) Receive a
        workspace a provider hands over, with the code it gave. FIRST with
        dry_run=true (the default): what arrives (instances, people, sizes),
        what this machine lacks, what does not pass; nothing changes. Tell the
        user, then dry_run=false: a job copies everything while it runs at the
        provider's, until ready (reception_status with handover_id). name: the
        workspace's name here when its own is taken; disk_gb: its disk here.
        Then switch_workspace."""
        given = {"code": code, "name": name, "disk_gb": disk_gb}
        if dry_run:
            return await machine(ctx, "receive_read", body=given)
        return await once(ctx, "receive_workspace", idempotency_key, {"code": code, "name": name, "disk_gb": disk_gb},
                          lambda: machine(ctx, "receive", wait_seconds, body=given))

    @server.tool()
    async def reception_status(handover_id: str, ctx: Context) -> dict:
        """(admin token of the machine) A reception on this machine: its phase
        (receiving, ready, switching, switched, interrupted, cancelled), the
        workspace, the copy's progress. No secret."""
        return await machine(ctx, "reception_status", handover_id=handover_id)

    @server.tool()
    async def switch_workspace(handover_id: str, ctx: Context, confirm: str = "", wait_seconds: int = 0,
                               idempotency_key: str = "") -> dict:
        """(admin token of the customer's machine, never a CI's) Switch a
        received workspace to this machine (its reception ready): the
        provider's instances stop behind the maintenance page, their last
        changes come here, they start here and are checked, the names pass; if
        one fails all run at the provider's again. confirm=<the workspace's
        name here>, given only after the user agreed. A job (get_job)."""
        return await once(ctx, "switch_workspace", idempotency_key, {"handover_id": handover_id},
                          lambda: machine(ctx, "switch_workspace", wait_seconds, handover_id=handover_id,
                                          confirm=confirm))

    @server.tool()
    async def move_status(server_name: str, ctx: Context) -> dict:
        """(admin token of the machine) The move of an instance to another
        machine: its sizes and names, each machine of a link with its load and
        room or why it cannot hold it, the move (or its return) under way."""
        return await machine(ctx, "move_status", server=server_name)

    @server.tool()
    async def move_instance(server_name: str, ctx: Context, step: str = "prepare", link: str = "", confirm: str = "",
                            wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """(admin token of the machine, never a CI's) Move an instance of a
        workspace to the machine of a link (move_status lists them), a step at
        a time: prepare (with link: made there, its files and database copied
        while it runs here), complete (it stops here, starts there, its names
        pass; the stop is measured), cancel (before complete), delete_copy
        (the stopped copy kept here 7 days, deleted now). Every step:
        confirm=<server name>, given only after the user agreed. A job
        (get_job). Its return: move_back."""
        if step not in apiv1.MOVE_STEPS:
            raise ToolError(f"step is one of {', '.join(apiv1.MOVE_STEPS)}")
        return await once(ctx, "move_instance", idempotency_key, {"server_name": server_name, "step": step,
                                                                  "link": link},
                          lambda: machine(ctx, f"move:{step}", wait_seconds, server=server_name, confirm=confirm,
                                          body={"link": link} if step == "prepare" else {}))

    @server.tool()
    async def move_back(server_name: str, ctx: Context, step: str = "prepare", confirm: str = "",
                        wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """(admin token of the machine, never a CI's) Bring a moved instance
        back to this machine, a step at a time: prepare (the files that
        changed and its whole database copied here, it runs there meanwhile),
        complete (it stops there, starts here, its names pass back), cancel
        (before complete), delete_copy (the stopped copy left on the other
        machine deleted now). Every step: confirm=<server name>, given only
        after the user agreed. A job (get_job)."""
        if step not in apiv1.MOVE_STEPS:
            raise ToolError(f"step is one of {', '.join(apiv1.MOVE_STEPS)}")
        return await once(ctx, "move_back", idempotency_key, {"server_name": server_name, "step": step},
                          lambda: machine(ctx, f"back:{step}", wait_seconds, server=server_name, confirm=confirm))

    # --- a machine behind NAT and its central panel (AD-017 §17.6): the pages' code (app.agent_relay_act,
    # app.link_relay_act), the same answers

    async def through_relay(ctx: Context, hook: str, call, wait_seconds: int = 0) -> dict:
        if api.get(hook) is None:
            raise ToolError("This OmniaCLI has no relay of the central panel through MCP")
        if token_of(ctx) is None:
            raise ToolError("forbidden: this is set on the machine itself, not through a link")
        if settings.token_servers(token_of(ctx)):
            raise ToolError("forbidden: this token reaches some servers only, and this is the machine's")
        code, data = await call(api[hook])
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        job = jobs.get(str(data.get("job") or "")) if data.get("job") else None
        if job is None:
            return data
        await _wait(job, wait_seconds)
        return job_dict(ctx, job, tail=30)

    @server.tool()
    async def agent_relay_status(ctx: Context) -> dict:
        """(admin token of the machine) Whether this machine's SSH is
        published through a relay for the central panel that manages it
        (AD-017 §17.6): the link to the relay, its address, the port of its
        loopback (tunnel_port) the central's link names, the tunnel now, the
        fingerprints of the central panels' keys let in, and choices (the
        links that may be the relay, or why not). No secret."""
        return await through_relay(ctx, "agent_relay", lambda act: act("status", as_principal(ctx), source_of(ctx)))

    @server.tool()
    async def agent_relay_publish(relay: str, ctx: Context, wait_seconds: int = 0) -> dict:
        """(admin token of the machine, never a CI's) Publish this machine's
        SSH through relay (one of its links, a machine with a public address
        it reaches): a job that makes the tunnel's key, asks the relay to let
        it listen on one port and to let the central panels this machine's
        link user lets in open that port only, then keeps the tunnel up. Its
        result says the port to give the central's link (link_relay)."""
        return await through_relay(ctx, "agent_relay", lambda act: act("publish", as_principal(ctx), source_of(ctx),
                                                                       "", {"relay": relay}), wait_seconds)

    @server.tool()
    async def agent_relay_remove(ctx: Context, wait_seconds: int = 0) -> dict:
        """(admin token of the machine, never a CI's) Stop publishing this
        machine's SSH through its relay: a job that takes the tunnel away
        here and its lines on the relay."""
        return await through_relay(ctx, "agent_relay", lambda act: act("remove", as_principal(ctx), source_of(ctx)),
                                   wait_seconds)

    @server.tool()
    async def link_relay(link: str, ctx: Context, relay_host: str = "", relay_port: int = 22,
                         tunnel_port: int = 0, relay_host_key: str = "", machine_host_key: str = "",
                         fetch_machine_key: bool = False) -> dict:
        """(admin token of the machine, never a CI's) Reach the machine of
        link (an SSH link) through a relay, behind NAT: relay_host and
        relay_port its sshd, tunnel_port the port of its loopback the
        machine's tunnel listens on (the machine's agent_relay_status says
        it). Without relay_host_key the answer gives the relay's key
        (saved: false): show its fingerprint to the user to compare, then
        call again with it. fetch_machine_key=true reads the machine's own
        key through the relay the same way. relay_host empty: directly again."""
        body = {"host": relay_host, "port": relay_port, "host_key": relay_host_key or None,
                "tunnel_port": tunnel_port or None, "machine_host_key": machine_host_key or None,
                "fetch_machine_key": fetch_machine_key}
        return await through_relay(ctx, "link_relay", lambda act: act(link, as_principal(ctx), "", body))

    # --- a linked machine's identities carried to this central panel (AD-018 slice 1): the pages' code
    # (app.identity_act), the same answers

    async def identities(ctx: Context, op: str, link: str, **body) -> dict:
        if api.get("identity") is None:
            raise ToolError("This OmniaCLI has no import of identities through MCP")
        if token_of(ctx) is None:
            raise ToolError("forbidden: the identities of a machine are imported on the central panel, not through "
                            "a link")
        if settings.token_servers(token_of(ctx)):
            raise ToolError("forbidden: this token reaches some servers only, and this is the central panel's")
        code, data = await api["identity"](op, link, as_principal(ctx), source_of(ctx), "", body)
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        return data

    # --- the destinations of a linked machine kept on this central panel (AD-016 §16.4, slice 4): the pages' code
    # (app.kept_act), the same answers

    async def link_destinations(ctx: Context, op: str, link: str, **body) -> dict:
        if api.get("offsite_link") is None:
            raise ToolError("This OmniaCLI keeps no destinations of linked machines through MCP")
        if token_of(ctx) is None:
            raise ToolError("forbidden: the destinations of a machine are kept on the central panel, not through a "
                            "link")
        if settings.token_servers(token_of(ctx)):
            raise ToolError("forbidden: this token reaches some servers only, and this is the central panel's")
        code, data = await api["offsite_link"](op, link, as_principal(ctx), source_of(ctx), "", body)
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        return data

    @server.tool()
    async def link_destinations_status(link: str, ctx: Context) -> dict:
        """(admin token of the central panel) Whether this panel keeps the
        backup destinations of the machine of link (AD-016): on, since when
        and by whom, when they were read last and why not, the destinations
        (name, workspace, kind, the fingerprint of the key, first and last
        seen) and the keys superseded kept (with the oldest copy at their
        place: why they are kept). Never a setting, a secret or a key."""
        return await link_destinations(ctx, "status", link)

    @server.tool()
    async def keep_link_destinations(link: str, confirm: str, on: bool, ctx: Context) -> dict:
        """(admin token of the central panel, never a CI's) on=true: this
        panel keeps a copy of the backup destinations of the machine of link,
        with their passwords and keys (read through the link now, again when
        they change, at most 10 minutes later), so that a machine stopped can
        be restored elsewhere from its copies. on=false: the copy here is
        deleted. confirm = the link's name. Ask the user before: on a
        customer's machine only after the customer agreed."""
        return await link_destinations(ctx, "switch", link, confirm=confirm, on=on)

    @server.tool()
    async def link_offsite_copies(link: str, ctx: Context) -> dict:
        """(admin token of the central panel) The copies off site of the
        machine of link when it does not answer (AD-016): this panel lists
        the destinations it keeps for it (5 s each, nothing kept) and says
        the backups of its instances found there with their facts (server,
        role, file, time, kind, size, the destinations holding each, and
        download: the page's address of the decrypted download). answers:
        true and no rows when the machine answers. In the access log. Never a
        setting, a secret, a key or a path."""
        if api.get("offsite_stopped") is None:
            raise ToolError("This OmniaCLI reads no copies of linked machines through MCP")
        if token_of(ctx) is None:
            raise ToolError("forbidden: the copies of a machine are read on the central panel, not through a link")
        if settings.token_servers(token_of(ctx)):
            raise ToolError("forbidden: this token reaches some servers only, and this is the central panel's")
        code, data = await api["offsite_stopped"](link, as_principal(ctx), "")
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        return data

    @server.tool()
    async def restore_offsite_copy(link: str, destination: str, server: str, file: str, ctx: Context,
                                   role: str = "production", target: str = "", workspace: str = "", name: str = "",
                                   neutralize: bool = True, add_repositories: bool = False,
                                   allow_missing: bool = False, dry_run: bool = True) -> dict:
        """(admin token of the central panel) A copy off site of the machine
        of link (a row of link_offsite_copies) made a new instance on another
        machine linked here (AD-016): this panel opens the copy's facts with
        the credentials it keeps and sends them to that machine, which plans
        from them; created, the machine brings the copy from the destination
        itself in its job (first step «Bring the backup from <destination>»),
        decrypts it and checks its SHA-256. dry_run=true (the default): the
        machines it may go to (targets, each with why not) and the plan of the
        one chosen (target, or the first that can hold it); nothing started.
        Ask the user, then dry_run=false with target: the job there (job,
        url). In the access log. Never a setting, a secret or a key."""
        if api.get("offsite_restore") is None:
            raise ToolError("This OmniaCLI restores no copies of linked machines through MCP")
        if token_of(ctx) is None:
            raise ToolError("forbidden: a copy of a machine is restored from the central panel, not through a link")
        if settings.token_servers(token_of(ctx)):
            raise ToolError("forbidden: this token reaches some servers only, and this is the central panel's")
        need_neutralized(ctx, neutralize, "restore_offsite_copy")
        params = {"link": link, "destination": destination, "server": server, "role": role, "file": file,
                  "target": target, "workspace": workspace, "name": name, "neutralize": neutralize,
                  "add_repositories": add_repositories, "allow_missing": allow_missing}
        code, data = await api["offsite_restore"]("plan" if dry_run else "create", as_principal(ctx), "", params)
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        return data

    @server.tool()
    async def identity_import_status(link: str, ctx: Context) -> dict:
        """(admin token of the central panel) The dry run of the identities
        of the workspaces of the machine of link (AD-018): for each workspace
        its items (people, roles, custom roles, two-step verification,
        passkeys by RP ID, single sign-on, tokens, OAuth grants, invitations,
        GitHub webhooks on the portal) with their count and verdict: same (it
        passes the same), redo (who does it again) or stays; each person with
        the name it arrives as (a name taken here: <name>.<workspace>); and
        what was imported (imported). No secret; nothing changes."""
        return await identities(ctx, "status", link)

    @server.tool()
    async def identity_import(link: str, confirm: str, ctx: Context) -> dict:
        """(admin token of the central panel, never a CI's) Import the
        identities of the machine of link here, with the same password
        hashes and secrets (TOTP, passkeys, SSO, tokens, grants); the machine
        is not changed. confirm = the link's name. Run
        identity_import_status first and tell the user the people renamed."""
        return await identities(ctx, "import", link, confirm=confirm)

    @server.tool()
    async def identity_import_delete(link: str, confirm: str, ctx: Context) -> dict:
        """(admin token of the central panel, never a CI's) Delete what was
        imported from the machine of link (the undo); the machine is not
        touched. confirm = the link's name."""
        return await identities(ctx, "delete", link, confirm=confirm)

    @server.tool()
    async def identity_home(link: str, confirm: str, on: bool, ctx: Context) -> dict:
        """(admin token of the central panel, never a CI's) on=true: this
        panel becomes the home of the imported workspaces of the machine of
        link (AD-018 slice 2): their people log in here with the same password
        and app, their tokens call this panel's REST API and MCP, and every
        request goes to the machine with their scope (the machine is told; its
        own login stays). on=false: no more. A workspace named like one here
        or of another import's refuses it. The webhooks of their CI follow
        (AD-018 slice 4): hooks_job is the machine's job that moves them onto
        the instances' own names (back, when off), the same webhooks with the
        same secrets. confirm = the link's name."""
        return await identities(ctx, "home", link, confirm=confirm, on=on)

    @server.tool()
    async def identity_pass(link: str, confirm: str, ctx: Context) -> dict:
        """(admin token of the central panel, never a CI's) The pass of the
        machine of link (AD-018 slice 5): the workspaces this panel serves
        for it are frozen there, imported again and passed. Their people log
        in here only from now, with the same password and app, and change
        them here; their login on the machine is off and their secrets there
        are deleted after 7 days. links: the one-time links of a second step
        to set up again (a passkey made on another name, none where the
        portal asks one), each shown once: give each to its person, never
        print it elsewhere. confirm = the link's name."""
        return await identities(ctx, "pass", link, confirm=confirm)

    @server.tool()
    async def identity_return(link: str, confirm: str, ctx: Context) -> dict:
        """(admin token of the central panel, never a CI's) «Back to the
        machine» (AD-018 slice 5), within the 7 days of the pass of link's
        machine: the people who changed here since (password, app, passkeys)
        go back to it, their login there is on again and this panel serves
        them no more. After the 7 days it is refused: a handover then.
        confirm = the link's name."""
        return await identities(ctx, "return", link, confirm=confirm)

    @server.tool()
    async def identity_factor_link(link: str, confirm: str, person: str, ctx: Context) -> dict:
        """(admin token of the central panel, never a CI's) A new one-time
        link of a second step for person (its name here), a person of the
        machine of link that passed (AD-018 slice 5): with it and its password
        the person sets up the code of an app. The link of before ends;
        made.url is shown once and works 72 hours, once. confirm = the
        link's name."""
        return await identities(ctx, "factor_link", link, confirm=confirm, person=person)

    @server.tool()
    async def identity_reconcile(link: str, confirm: str, ctx: Context) -> dict:
        """(admin token of the central panel, never a CI's) The pass of the
        machine of link made the same here as the machine says it (AD-018
        slice 5): a pass whose answer was lost, with this panel's id, ends
        here too (links: the one-time links, shown once); a freeze with no
        pass under way here is taken back. Any other disagreement is refused
        and said. identity_import_status says first what it would do
        (reconcile). confirm = the link's name."""
        return await identities(ctx, "reconcile", link, confirm=confirm)

    # --- the portal's names and its passkeys' domain (AD-018 slice 3): the pages' code (app.portal_act)

    async def portal(ctx: Context, op: str, **body) -> dict:
        if api.get("portal") is None:
            raise ToolError("This OmniaCLI has no portal's names through MCP")
        if token_of(ctx) is None:
            raise ToolError("forbidden: the portal's names are set on its own panel, not through a link")
        if settings.token_servers(token_of(ctx)):
            raise ToolError("forbidden: this token reaches some servers only, and the portal is the machine's")
        code, data = await api["portal"](op, as_principal(ctx), source_of(ctx), "", body)
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        return data

    @server.tool()
    async def portal_status(ctx: Context) -> dict:
        """(admin token of the machine) The customers' portal's name and the
        staff's panel's (one site, one certificate), whether the machine's
        users log in at the portal too, the passkeys' domain (their RP ID)
        and the RP ID each name's passkeys are made on."""
        return await portal(ctx, "status")

    @server.tool()
    async def portal_publish(host: str, ctx: Context, panel: str | None = None) -> dict:
        """(admin token of the machine, never a CI's) Publish the customers'
        portal on host and the staff's panel on panel: one site of nginx with
        the two names, Let's Encrypt's certificate for both when they lead
        here, the maintenance page while OmniaCLI does not answer. On the
        portal the machine's users are refused, on the panel the customers.
        host empty: both taken away; panel not given: the one of now. A job:
        follow it with get_job."""
        return await portal(ctx, "publish", host=host, panel=panel)

    @server.tool()
    async def portal_passkeys(domain: str, ctx: Context, confirm: str = "") -> dict:
        """(admin token of the machine, never a CI's) The passkeys' domain:
        the RP ID of the passkeys made on the portal's and the staff's
        panel's names, a domain both are under (as esempio.it), chosen once;
        empty: each name its own. When passkeys of the RP IDs of now would
        stop working the answer says how many: send confirm = the domain
        (or off) after telling the user."""
        return await portal(ctx, "passkeys", domain=domain, confirm=confirm)

    @server.tool()
    async def portal_panel_second_factor(user: str, required: bool, ctx: Context) -> dict:
        """(admin token of the machine, never a CI's) Whether user, a user
        of this machine, gives a second step when logging in at the staff's
        panel's name: required=true (the default) or false (a password
        alone opens the panel: say to the user that a stolen password then
        reaches every machine)."""
        return await portal(ctx, "panel_second_factor", user=user, required=required)

    # --- the protection of this panel (AD-017 slice 7): the pages' code (app.central_backup_act), the same answers

    async def central(ctx: Context, op: str, wait_seconds: int = 0, **body) -> dict:
        if api.get("central_backup") is None:
            raise ToolError("This OmniaCLI has no protection of its panel through MCP")
        if token_of(ctx) is None:
            raise ToolError("forbidden: the protection of a panel is set on that panel, not through a link")
        if settings.token_servers(token_of(ctx)):
            raise ToolError("forbidden: this token reaches some servers only, and the protection of this panel is "
                            "the machine's")
        code, data = await api["central_backup"](op, as_principal(ctx), source_of(ctx), "", body)
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        job = jobs.get(str(data.get("job") or "")) if data.get("job") else None
        if job is None:
            return data
        await _wait(job, wait_seconds)
        return job_dict(ctx, job, tail=30)

    @server.tool()
    async def central_backup_status(ctx: Context) -> dict:
        """(admin token of the machine) The protection of this panel: where
        and when its own state (links and their tokens, SSH keys, people,
        options, destinations, access log) is sealed and copied every night,
        the key's fingerprint and whether its passphrase was confirmed,
        why_not (empty when it runs), the next and the last run. No secret."""
        return await central(ctx, "status")

    @server.tool()
    async def central_backup_configure(ctx: Context, destination: str | None = None, time: str | None = None,
                                       enabled: bool | None = None) -> dict:
        """(admin token of the machine, never a CI's) Set where (a destination
        of the machine, central_backup_status lists them; "" for none) and
        when (HH:MM, every day, by the machine's clock) this panel's state is
        sealed and copied; enabled=false stops the nightly run. What is not
        given stays as it is."""
        given = {"destination": destination, "time": time, "enabled": enabled}
        return await central(ctx, "save", **{k: v for k, v in given.items() if v is not None})

    @server.tool()
    async def central_backup_new_key(ctx: Context, replace: bool = False) -> dict:
        """(admin token of the machine, never a CI's) Make the key the backups
        are sealed to. The answer has the recovery passphrase ONCE: this panel
        forgets it and cannot open its own backups. Give it to the user to
        keep offline (a password manager, paper in a safe), never in a chat
        log of others; then central_backup_confirm_key with it typed back.
        replace=true replaces a key there is (the backups made with it open
        with its passphrase only)."""
        return await central(ctx, "new_key", replace=replace)

    @server.tool()
    async def central_backup_confirm_key(passphrase: str, ctx: Context) -> dict:
        """(admin token of the machine, never a CI's) The passphrase of the
        new key typed back by the user, to show it was kept: from then the
        backup runs at its time."""
        return await central(ctx, "confirm_key", passphrase=passphrase)

    @server.tool()
    async def central_backup_run(ctx: Context, wait_seconds: int = 0) -> dict:
        """(admin token of the machine, never a CI's) Back this panel up now,
        as at night: a job (get_job)."""
        return await central(ctx, "run", wait_seconds)

    # --- where the backups go off site (AD-016 §16.1): the pages' code (app.offsite_act), the same answers

    async def offsite(ctx: Context, op: str, **body) -> dict:
        if api.get("offsite") is None:
            raise ToolError("This OmniaCLI has no destinations of the backups through MCP")
        code, data = await api["offsite"](op, as_principal(ctx), "", body)
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        return data

    def offsite_machine(ctx: Context) -> None:
        if token_of(ctx) is None:
            raise ToolError("forbidden: the default destination of a machine is set on that machine, not through a "
                            "link")
        if settings.token_servers(token_of(ctx)):
            raise ToolError("forbidden: this token reaches some servers only, and the default destination is the "
                            "machine's")
        if ci_of(ctx):
            raise ToolError("forbidden: a CI token never sets the destinations of the backups")

    @server.tool()
    async def instance_destination(server_name: str, role: str, ctx: Context) -> dict:
        """(developer token) Where the instance's backups are copied off site,
        encrypted: value (its choice; "" the server's default), effective (the
        destination now; empty for a workspace's token when it is the server's),
        why (instance, default, none, test, staging) and options, the
        destinations it may choose."""
        need(ctx, "instance_destination")
        inst = instance(server_name, role, ctx)
        return (await offsite(ctx, "view", server=inst.server, role=inst.role))

    @server.tool()
    async def set_instance_destination(server_name: str, role: str, destination: str, ctx: Context) -> dict:
        """(admin token for a production, developer for a test) Choose where
        every backup of the instance is copied, encrypted, from the next one:
        a destination of instance_destination's options, or "" for the
        server's default. The copies made before stay where they are."""
        need(ctx, "set_instance_destination")
        inst = instance(server_name, role, ctx)
        return await offsite(ctx, "instance", server=inst.server, role=inst.role, destination=destination)

    # --- the recovery at a minute of a workspace's production: the pages' code (app.pitr_act), the same answers

    async def pitr(ctx: Context, tool: str, server_name: str, op: str, confirm: str = "", confirm_needed: bool = True,
                   wait_seconds: int = 0, **body) -> dict:
        need(ctx, tool)
        if api.get("pitr") is None:
            raise ToolError("This OmniaCLI has no recovery at a minute through MCP")
        inst = instance(server_name, "production", ctx)
        if op != "state":
            production(ctx, tool, inst, confirm, confirm_needed)
        code, data = await api["pitr"](op, inst.server, as_principal(ctx), "", body, source=source_of(ctx))
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        if "job" in data:
            job = jobs.get(data["job"])
            await _wait(job, wait_seconds)
            return job_dict(ctx, job, tail=30)
        return data

    @server.tool()
    async def pitr_status(server_name: str, ctx: Context) -> dict:
        """(developer token) The recovery at a minute of a workspace's
        production: enabled, since, days (the days kept), first and last (the
        minutes a staging can be made at, this machine's time), bases (the full
        copies), size (bytes of the copies and the record of the changes), and
        room: free, the bytes a day of changes (per_day), what the days are
        expected to need, fits false when the disk has not the room (free room
        or keep fewer days: it is never shortened by itself)."""
        return await pitr(ctx, "pitr_status", server_name, "state")

    @server.tool()
    async def set_pitr_days(server_name: str, days: int, ctx: Context) -> dict:
        """(admin token, never a CI's) The days the recovery at a minute of a
        production keeps, 1 to 35: from the next full copy (each night). More
        days take more disk: pitr_status says how much."""
        return await pitr(ctx, "set_pitr_days", server_name, "settings", confirm_needed=False, days=days)

    @server.tool()
    async def pitr_enable(server_name: str, ctx: Context, confirm: str = "", wait_seconds: int = 0) -> dict:
        """(admin token and confirm=<server name>, never a CI's) Switch the
        recovery at a minute of a production on: its database keeps the
        record of every change, compressed, and a full copy each night. The
        database restarts once, for a few seconds. A job (get_job)."""
        return await pitr(ctx, "pitr_enable", server_name, "enable", confirm, wait_seconds=wait_seconds)

    @server.tool()
    async def pitr_disable(server_name: str, ctx: Context, confirm: str = "", wait_seconds: int = 0) -> dict:
        """(admin token and confirm=<server name>, never a CI's) Switch the
        recovery at a minute of a production off, without a restart: nothing
        more is kept, and the full copies and the record of the changes are
        deleted (no staging at a past minute any more). A job (get_job)."""
        return await pitr(ctx, "pitr_disable", server_name, "disable", confirm, wait_seconds=wait_seconds)

    @server.tool()
    async def destinations_status(ctx: Context) -> dict:
        """(admin token of the machine) The machine's default destination of
        the backups (since when), every destination (kind, folder, workspace,
        whether its key was ever shown) and where each instance's backups go.
        No secret."""
        need(ctx, "destinations_status")
        offsite_machine(ctx)
        return await offsite(ctx, "status")

    @server.tool()
    async def set_default_destination(destination: str, ctx: Context, key_saved: bool = False) -> dict:
        """(admin token of the machine, never a CI's) Make a destination of
        the machine the default: the productions that choose none copy every
        backup there from the next one; "" none. When its key was never shown
        on the page, ask the user to keep it (Show the key) and pass
        key_saved=true: without the key the copies cannot be read elsewhere."""
        need(ctx, "set_default_destination")
        offsite_machine(ctx)
        return await offsite(ctx, "default", destination=destination, key_saved=key_saved)

    @server.tool()
    def list_actions(server_name: str, role: str, ctx: Context) -> list[dict]:
        """The actions of the instance's type (Odoo in Docker: Pull image,
        Update modules...; a venv's Odoo: pip, the modules...): id, label, the
        role they need, their parameters. Run one with run_action."""
        need(ctx, "list_actions")
        inst = instance(server_name, role, ctx)
        return [{"id": a.id, "label": a.label, "role": a.role, "tooltip": a.tooltip if isinstance(a.tooltip, str) else "",
                 "params": [{"key": f.key, "label": f.label, "kind": f.kind, "default": f.default,
                             "choices": [list(c) for c in (f.choices or ())]} for f in a.params]}
                for a in inst.plugin.actions() if a.scope == "instance" and a.applies_to(inst)]

    @server.tool()
    async def run_action(server_name: str, role: str, action: str, ctx: Context, params: dict | None = None,
                         confirm: str = "", wait_seconds: int = 0) -> dict:
        """Run an action of list_actions on an instance, with its params
        ({key: value}). A production's: an admin token and confirm=<server name>."""
        inst = acting(ctx, "run_action", server_name, role, confirm)
        found = next((a for a in inst.plugin.actions() if a.id == action and a.scope == "instance"
                      and a.applies_to(inst)), None)
        if found is None:
            raise ToolError(f"{inst.plugin.label} has no action {action} for {inst.key}: see list_actions")
        token_role = role_of(ctx)
        if ACCESS_ROLES.index(token_role) < ACCESS_ROLES.index(found.role):
            raise ToolError(f"{action} needs the role {found.role}; this token is {token_role}")
        why = capabilities.refusal(grant_of(ctx), capabilities.of_action(found))
        if why is not None:
            raise ToolError(why)
        given = dict(params or {})
        values = {}
        for f in found.params:
            raw = given.get(f.key, f.default)
            if f.kind == "checkbox":
                values[f.key] = raw in (True, "true", "1", 1, "on")
            elif f.kind == "number":
                try:
                    values[f.key] = int(raw) if raw not in (None, "") else None
                except (TypeError, ValueError):
                    raise ToolError(f"{f.key}: a whole number") from None
            else:
                values[f.key] = "" if raw is None else str(raw).strip()
        try:
            if found.prepare is not None:
                values = found.prepare(inst, values)
        except ActionRefused as exc:
            raise ToolError(str(exc)) from exc
        return await submit(ctx, found.title_of(inst, values), inst, lambda job: found.run(job, inst, values),
                            wait_seconds)

    @server.tool()
    async def verify_backup(server_name: str, role: str, file: str, ctx: Context, wait_seconds: int = 0) -> dict:
        """Check a backup of list_backups: its SHA-256, then a restore tried in
        a database of its own, dropped after (the instance is not touched)."""
        need(ctx, "verify_backup")
        inst = instance(server_name, role, ctx)
        if not inst.plugin.has_verify:
            raise ToolError(f"{inst.plugin.label} cannot try a restore")
        path = settings.backup_dir / inst.server / inst.role / file
        if "/" in file or not file.endswith(".zip") or not path.is_file():
            raise ToolError(f"No backup {file} of {inst.key}")
        return await submit(ctx, f"Verify backup {file} of {inst.key}", inst,
                            lambda job: backupcheck.verify(job, inst, path), wait_seconds)

    @server.tool()
    async def full_archive(server_name: str, role: str, ctx: Context, wait_seconds: int = 0) -> dict:
        """The full archive of an instance in its backups: the backup, each
        repository's code at its commit, the configuration, a manifest with
        checksums (another OmniaCLI makes the instance again from it). A
        production's needs an admin token."""
        need(ctx, "full_archive")
        inst = instance(server_name, role, ctx)
        if inst.role == "production" and role_of(ctx) != "admin":
            raise ToolError("full_archive of a production needs an MCP token with role admin")
        folder = settings.backup_dir / inst.server / inst.role
        return await submit(ctx, f"Full archive of {inst.key}", inst,
                            lambda job: instancearchive.make(job, inst, folder), wait_seconds)

    @server.tool()
    async def instance_monitor(server_name: str, role: str, ctx: Context, period: str = "24h") -> dict:
        """Whether an instance is well now and its load over a period (1h,
        24h, 7d or 14d), as its page's Monitoring tab shows it: verdict
        (state good, look with its causes, down, stopped or none: not
        measured yet; its causes: cpu, memory, workers, database, slow,
        errors, killed, mail: e-mails not sent in 24 hours with the class of
        their main reason, space), the tiles (answered: percent of the monitor's checks;
        response: median and p95 in seconds, failed: percent of 5xx, both from
        Odoo's log read every 5 minutes, null with their reason when there is
        none; memory: its maximum against what is granted, MiB), load.points
        (Odoo and its own database apart: CPU in percent of the cores granted,
        memory in MiB), requests (totals, points, the slowest pages from the
        developer up) and log (its counts over 24 hours and 7 days, from the
        developer up; api for the machine's tokens and the developers) and
        mail (from the developer up: sent and bounced from the log, received
        and not sent from the database every 5 minutes, by 5 minutes, hour or
        day; the failures by class, never their text; a staging's held) and
        space (from the developer up: the database's size and the
        attachments' in bytes, a point a day kept 400 days, the growth a day,
        the disk that holds it and the day it is full; its cause space: the
        disk over its warning or full within 14 days). No address, query
        string, path or text of the log. Read only."""
        need(ctx, "instance_monitor")
        if api.get("monitor") is None:
            raise ToolError("This OmniaCLI has no monitor of the instances through MCP")
        inst = instance(server_name, role, ctx)
        if period not in ("1h", "24h", "7d", "14d"):
            raise ToolError("The period is one of 1h, 24h, 7d, 14d")
        role = role_of(ctx)
        # the slowest pages and the log from the developer up, the API calls for the machine's admins and the
        # developers (UX-018 §6.1), as the page and the REST API say them
        return await api["monitor"](inst, period, view_of(ctx) is not None, can_act=role in ("developer", "admin"),
                                    api_row=role == "developer" or (role == "admin" and not scope_of(ctx)))

    @server.tool()
    async def instance_monitor_page(server_name: str, role: str, path: str, ctx: Context, period: str = "24h") -> dict:
        """(developer token) The detail of one row of the 10 slowest pages
        of instance_monitor (requests.pages[].path) over a period (1h, 24h,
        7d, 14d): count, mean, max, median and p95 in seconds, the 12
        classes of its times (edges), its calls hour by hour (hours[].count,
        null when the hour was not read or the page was not among its 50
        slowest), its 10 slowest calls (t, seconds, sql: seconds in SQL,
        queries) and the split by model.method of the calls Odoo 19 names
        with #model.method. No query string, address or text of the log.
        Read only."""
        need(ctx, "instance_monitor_page")
        if api.get("monitor_page") is None:
            raise ToolError("This OmniaCLI has no detail of the slowest pages through MCP")
        inst = instance(server_name, role, ctx)
        code, data = api["monitor_page"](inst, path, period, as_principal(ctx))
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        return data

    async def profiling(ctx: Context, tool: str, server_name: str, role: str, op: str, **body) -> dict:
        need(ctx, tool)
        machine_only(ctx, tool)
        if api.get("profiling") is None:
            raise ToolError("This OmniaCLI has no Odoo profiler through MCP")
        inst = instance(server_name, role, ctx)
        code, data = await api["profiling"](op, inst, as_principal(ctx), "", body)
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        return data

    @server.tool()
    async def profiling_status(server_name: str, role: str, ctx: Context, path: str = "") -> dict:
        """(admin token of the machine) Odoo's profiler of an instance:
        whether its window is open and until when (Unix time), who opened it
        from here, and with path (a page of instance_monitor's
        requests.pages) the profiles of that page saved in the last 7 days:
        their URL, seconds, queries, their 3 slowest queries cut at 300
        characters, the address of Odoo's speedscope view. Only the
        sessions of the users who switch profiling on in Odoo's debug menu
        are recorded. The profiles hold the customer's data: never for a
        workspace's token; read on demand, never kept."""
        return await profiling(ctx, "profiling_status", server_name, role, "state", path=path)

    @server.tool()
    async def profiling_open(server_name: str, role: str, minutes: int, ctx: Context, path: str = "") -> dict:
        """(admin token of the machine, never a CI's) Open the window of
        Odoo's profiler of an instance for 15 or 30 minutes (the parameter
        base.profiling_enabled_until); it closes by itself. Then each user
        who switches profiling on in Odoo's debug menu has the requests of
        that session saved. In the access log with who and until when."""
        return await profiling(ctx, "profiling_open", server_name, role, "open", minutes=minutes, path=path)

    @server.tool()
    async def profiling_close(server_name: str, role: str, ctx: Context) -> dict:
        """(admin token of the machine, never a CI's) Close the window of
        Odoo's profiler of an instance now: its parameter as it was before
        it was opened from here. A user who had switched profiling on keeps
        it until the end the window had then. In the access log."""
        return await profiling(ctx, "profiling_close", server_name, role, "close")

    @server.tool()
    async def database_report(server_name: str, role: str, ctx: Context) -> dict:
        """The health of an instance's database: size, connections, cache hits,
        the queries running for long, the costliest statements
        (pg_stat_statements, when installed), the largest tables, the indexes
        never used, the tables read whole (an index may be missing)."""
        need(ctx, "database_report")
        try:
            return await pgreport.report(instance(server_name, role, ctx))
        except JobFailed as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def stop_job(job_id: str, ctx: Context) -> dict:
        """Stop a running job (a stuck pull, a long backup)."""
        need(ctx, "stop_job")
        job = jobs.get(job_id)
        if job is None or not job_seen(ctx, job):
            raise ToolError(f"No job {job_id}")
        if not jobs.stop(job_id, source_of(ctx)):
            raise ToolError(f"{job_id} is not running")
        return job_dict(ctx, job)

    # --- a database from outside into a new instance ----------------------

    def calls_through_a_link(ctx: Context) -> bool:
        _, _, token = (ctx.headers or {}).get("authorization", "").partition(" ")
        return authenticator.token_name(token.strip()) is None

    @server.tool()
    def upload_backup(ctx: Context, name: str, size: int, workspace: str = "", link: str = "",
                      sha256: str = "") -> dict:
        """(admin token) Step 1 of "restore the database X on the server Y as a
        new instance": a one-time upload URL (valid 30 minutes, for this token
        only) where you PUT the file with the same Authorization: Bearer header.
        The file: an Odoo backup zip (dump.sql, filestore/, manifest.json, as
        odoo db dump or the database manager make it), name ending in .zip, or
        a plain SQL dump of pg_dump, name ending in .sql. size: its exact size
        in bytes; sha256: its SHA-256, checked when given. workspace: the
        workspace that will hold the new instance (a workspace's token: its
        own). link: the linked machine to send it to (list_links), e.g.
        upload_backup(name="acme.zip", size=1234, workspace="acme",
        link="lab1"): you still PUT here, this OmniaCLI sends it on (a job,
        get_job) and keeps no copy. Then restore_new_instance (through
        call_linked for a link) with the file the answer names."""
        need(ctx, "upload_backup")
        if restores is None:
            raise ToolError("This OmniaCLI takes no upload")
        if calls_through_a_link(ctx):
            raise ToolError("upload_backup through a link: call it on the OmniaCLI you talk to, with link=<this machine>")
        _, _, token = (ctx.headers or {}).get("authorization", "").partition(" ")
        request = getattr(ctx.request_context, "request", None)
        base = str(getattr(request, "base_url", "") or "")
        try:
            return restores["upload"](authenticator.token_name(token.strip()), scope_of(ctx), workspace, name, size,
                                      sha256, link, base)
        except ActionRefused as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def restore_new_instance(ctx: Context, file: str, workspace: str = "", dry_run: bool = True,
                                   name: str = "", neutralize: bool = True, staging_of: str = "",
                                   backup_of: str = "", add_repositories: bool = False,
                                   allow_missing: bool = False, wait_seconds: int = 0, template: str = "") -> dict:
        """(admin token) Step 2 of "restore the database X on the server Y as a
        new neutralized instance": a new instance of workspace made from the
        template of the database's Odoo version, the file restored into it,
        neutralized (no scheduled actions, no outgoing mail) unless
        neutralize=false: neutralized, it is a neutralized copy (kind
        neutralized_copy), never a production; a token marked «only
        neutralized copies» is refused neutralize=false. file: the name upload_backup answered (the
        workspace's import area), or with backup_of=<server> a backup of
        that server (list_backups). FIRST call it with dry_run=true (the
        default): nothing starts, the answer says the Odoo version, the
        modules installed in the database that have no code in the new
        instance, grouped by where they are (in_oca: OCA repositories of the
        catalog, which add_repositories=true adds; not_found: to be provided,
        e.g. a customer's private repository or Odoo Enterprise) and the
        room. Tell the user and ask before the second call, dry_run=false
        (with add_repositories=true and, only if the user accepts the
        missing modules, allow_missing=true): it answers a job (get_job).
        name: the new instance's name (default: the database's);
        staging_of=<a production of the workspace> makes it a staging of it
        (dated, its mail caught). template: a template of this machine
        (e.g. odooplm-20) instead of the one of the database's version,
        refused when its Odoo series is not the database's (never with
        staging_of); the dry run's new_instance.template says which one it
        uses. For a linked machine: call_linked(link,
        "restore_new_instance", {...}). Example: restore_new_instance(
        file="acme.zip", workspace="acme") then restore_new_instance(
        file="acme.zip", workspace="acme", dry_run=false,
        add_repositories=true)."""
        need(ctx, "restore_new_instance")
        if restores is None:
            raise ToolError("This OmniaCLI makes no instance from a database")
        need_neutralized(ctx, neutralize, "restore_new_instance")
        try:
            answer = await restores["restore"](caller(ctx), role_of(ctx), scope_of(ctx), workspace=workspace,
                                               file=file, backup_of=backup_of, name=name, neutralize=neutralize,
                                               staging_of=staging_of, dry_run=dry_run,
                                               add_repositories_=add_repositories, allow_missing=allow_missing,
                                               reaches=lambda s: sees(ctx, s), template_name=template)
        except ActionRefused as exc:
            raise ToolError(str(exc)) from exc
        job = jobs.get(answer.get("job") or "") if not dry_run else None
        if job is not None:
            await _wait(job, wait_seconds)
            answer["job"] = job_dict(ctx, job, tail=30)
        return answer

    # --- a local copy of an outside production: its database restored again, test made from it, a branch tried

    async def started_job(ctx: Context, tool: str, key: str, arguments: dict, start, wait_seconds: int) -> dict:
        """A tool whose job the pages' code starts (start(): the job, ActionRefused: why not), with its
        idempotency_key."""
        async def run():
            try:
                job = start()
            except ActionRefused as exc:
                raise ToolError(str(exc)) from exc
            await _wait(job, wait_seconds)
            return job_dict(ctx, job, tail=30)
        return await once(ctx, tool, key, arguments, run)

    @server.tool()
    async def restore_into_production(server_name: str, file: str, ctx: Context, backup_of: str = "",
                                      confirm: str = "", neutralize: bool | None = None, wait_seconds: int = 0,
                                      idempotency_key: str = "") -> dict:
        """(admin token) Restore a database into the production of an existing
        instance of a workspace, as «Restore a backup» of its Backups tab does,
        after a backup of what it replaces: its database is dropped. file: the
        name upload_backup answered (the workspace's import area; a backup zip,
        never a SQL dump), or with backup_of=<server> (or <server>/test) a
        backup of a server of the same workspace (list_backups).
        confirm=<server name>; never a CI token. neutralize (no scheduled
        actions, no outgoing mail): required on a production, and true makes
        it a neutralized copy; true by default on a staging or a copy. A token
        of neutralized copies only restores into a staging or a copy, never a
        production, and always neutralized. The answer is a job (get_job).
        Example: upload_backup(name="acme.zip", size=..., workspace="acme"),
        PUT it, then restore_into_production(server_name="acme-prod",
        file="acme.zip", confirm="acme-prod", neutralize=true)."""
        inst = acting(ctx, "restore_into_production", server_name, "production", confirm)
        if ci_of(ctx):
            raise ToolError(f"production_by_hand: A CI token never restores a database: {server_name}'s production, "
                            "a staging's included")
        if restores is None or "into" not in restores:
            raise ToolError("This OmniaCLI restores no database through MCP")
        who = as_principal(ctx)
        only = apiguard.neutralize_required(settings, who)
        if only and by_hand(inst):
            access_log.record("action", "token", who.name, "", "refused, neutralized copies only: "
                              f"restore_into_production into the production {server_name}", status=403)
            raise ToolError(f"neutralized_only: The token {who.name} makes neutralized copies only: {server_name} is "
                            "a production, never its own; a staging or a neutralized copy is")
        if neutralize is None:
            if by_hand(inst):
                raise ToolError(f"neutralize: say true or false: the database of the production {server_name} is "
                                "replaced, and neutralized it becomes a neutralized copy")
            neutralize = True
        need_neutralized(ctx, neutralize, "restore_into_production")
        return await started_job(ctx, "restore_into_production", idempotency_key,
                                 {"server_name": server_name, "file": file, "backup_of": backup_of,
                                  "neutralize": neutralize},
                                 lambda: restores["into"](inst, file, backup_of, source_of(ctx), neutralize, only,
                                                          lambda s: sees(ctx, s)), wait_seconds)

    @server.tool()
    async def copy_production_to_test(server_name: str, ctx: Context, filestore: str = "share",
                                      wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """(developer token) Copy production to test, as the server page's
        button: a new backup of production loaded into the test database,
        neutralized, the changed modules updated, test started. Production is
        only read (its backup): never stopped nor changed, so no confirm.
        filestore: share (hard links to production's, the default), copy (a
        copy of production's) or none (test without attachments). The answer
        is a job (get_job)."""
        need(ctx, "copy_production_to_test")
        instance(server_name, "test", ctx)
        if ci_of(ctx):
            raise ToolError("A CI token never copies production to test: it replaces test's database with "
                            "production's data")
        if api.get("copy_to_test") is None:
            raise ToolError("This OmniaCLI copies no production through MCP")
        srv = settings.servers[server_name]
        return await started_job(ctx, "copy_production_to_test", idempotency_key,
                                 {"server_name": server_name, "filestore": filestore},
                                 lambda: api["copy_to_test"](srv, filestore, source_of(ctx), role_of(ctx)),
                                 wait_seconds)

    @server.tool()
    async def switch_test_branch(server_name: str, repository: str, branch: str, ctx: Context,
                                 wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """(developer token) Put a repository of the test of an instance of a
        workspace on another branch (the branch for test of «Add a
        repository»): fetched and checked out, kept for test only, as the
        Update dialog does it (test stopped or restarted around it, what its
        type does after a pull); update_test after it when more is needed.
        Production's branch never changes. repository: its name, as
        server_status lists it. The answer is a job (get_job); its result
        says what to call next."""
        need(ctx, "switch_test_branch")
        instance(server_name, "test", ctx)
        if api.get("test_branch") is None:
            raise ToolError("This OmniaCLI switches no branch through MCP")
        return await started_job(ctx, "switch_test_branch", idempotency_key,
                                 {"server_name": server_name, "repository": repository, "branch": branch},
                                 lambda: api["test_branch"](server_name, repository, branch, source_of(ctx)),
                                 wait_seconds)

    @server.tool()
    async def add_repository(server_name: str, url: str, branch: str, ctx: Context, test_branch: str = "",
                             name: str = "", confirm: str = "", wait_seconds: int = 0,
                             idempotency_key: str = "") -> dict:
        """(admin token) Add a repository to an instance of a workspace, as
        «Add a repository»: cloned into its production and its test (test on
        test_branch when given, «another branch for test», else on branch),
        over https only (no user or token in url), with the git credentials
        of the instance or its workspace, or none for a public repository
        (never the machine's own nor its ssh keys), named in
        both odoo.conf, both restarted; then install its modules. name: its
        folder (empty: the last part of url). It changes production:
        confirm=<server name> on a production (not on a staging), never a CI
        token. The answer is a job (get_job).
        Example: add_repository(server_name="acme-main",
        url="https://git.example.com/acme/custom.git", branch="18.0",
        test_branch="18.0-dev", confirm="acme-main")."""
        inst = acting(ctx, "add_repository", server_name, "production", confirm)
        if ci_of(ctx):
            raise ToolError(f"production_by_hand: A CI token never adds a repository: it changes the production of "
                            f"{server_name}, a staging's included")
        if api.get("add_repository") is None:
            raise ToolError("This OmniaCLI adds no repository through MCP")
        asked = {"url": url, "branch": branch, "test_branch": test_branch, "name": name}
        return await started_job(ctx, "add_repository", idempotency_key, {"server_name": server_name, **asked},
                                 lambda: api["add_repository"](inst.server, asked, source_of(ctx), token=True),
                                 wait_seconds)

    # --- a workspace and a workspace's token made by a token (Carlo, 04/12/2026): the pages' Save of the workspaces'
    # form and of a workspace's Tokens (app.workspace_admin_act), an admin token of the machine only

    async def workspace_admin(ctx: Context, op: str, body: dict, dry_run: bool, workspace: str = "") -> dict:
        need(ctx, op)
        machine_only(ctx, op)
        if not _PLAIN.get():
            # a link (another machine acting here), an OAuth grant: never (review, 04/12/2026)
            raise ToolError(f"machine_token_required: {op} is for a token of the machine made on its token page: "
                            "never a link, an OAuth grant or a workspace's token")
        if api.get("workspace_admin") is None:
            raise ToolError("This OmniaCLI makes no workspace through MCP")
        request = getattr(ctx.request_context, "request", None)
        ip = (getattr(getattr(request, "client", None), "host", "") or "") if request is not None else ""
        code, data = await api["workspace_admin"](op, as_principal(ctx), ip, body, dry_run, workspace=workspace)
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        return data

    @server.tool()
    async def create_workspace(name: str, disk_gb: float, ctx: Context, memory_gb: float | None = None,
                               cpus: float | None = None, instances: int | None = None, label: str = "",
                               domain: str = "", storage: str = "", members: dict[str, str] | None = None,
                               force_disk: bool = False, dry_run: bool = True, idempotency_key: str = "") -> dict:
        """(admin token of the machine, never a workspace's, a CI's or one
        limited to some servers) Make a workspace, as Workspaces › New
        workspace saves it, with the same checks and refusals. FIRST with
        dry_run=true (the default): checked only, nothing written; then
        dry_run=false. name: 1-32 a-z 0-9 -; disk_gb: its disk (made with its
        first instance); memory_gb, cpus, instances: its limits (none: not
        limited); storage: one of the machine's storages (empty: the first);
        members: {user: role} of users of this machine; force_disk: promise
        room another workspace was promised. Then create_workspace_token for
        its token. idempotency_key: the same key with the same arguments
        within 24 hours answers the same.
        Example: create_workspace(name="sarp", disk_gb=50, memory_gb=4)."""
        body = {"name": name, "disk_gb": disk_gb, "memory_gb": memory_gb, "cpus": cpus, "instances": instances,
                "label": label, "domain": domain, "storage": storage, "members": members or {},
                "force_disk": force_disk}
        if dry_run:
            return await workspace_admin(ctx, "create_workspace", body, True)
        return await once(ctx, "create_workspace", idempotency_key, body,
                          lambda: workspace_admin(ctx, "create_workspace", body, False), keep=lambda answer: answer)

    @server.tool()
    async def create_workspace_token(workspace: str, name: str, ctx: Context, role: str = "developer",
                                     ci: bool = False, neutralized_only: bool = False,
                                     servers: list[str] | None = None, person: str = "", dry_run: bool = True,
                                     idempotency_key: str = "") -> dict:
        """(admin token of the machine, never a workspace's, a CI's or one
        limited to some servers) Make a token of one workspace, as its page's
        Tokens makes one: it sees that workspace's instances only, with role
        there (user, developer or admin), never a machine's tool, whatever its
        role. ci: a CI's token, which never acts on a production;
        neutralized_only: it makes neutralized copies only; servers: some of
        the workspace's servers only; person: a person of the workspace it
        never does more than. FIRST with dry_run=true (the default): checked
        only, no token. With dry_run=false the answer gives its value ONCE in
        token (only its hash stays here): give it to the user to keep as a
        password, never in a chat log of others. In the access log by who made
        it, never by its value. idempotency_key: a repeated call answers
        exists=true and token null, never the value again.
        Example: create_workspace_token(workspace="sarp", name="charles-sarp",
        role="developer", dry_run=false)."""
        body = {"name": name, "role": role, "ci": ci, "neutralized_only": neutralized_only,
                "servers": list(servers or []), "person": person}
        if dry_run:
            return await workspace_admin(ctx, "create_workspace_token", body, True, workspace)
        return await once(ctx, "create_workspace_token", idempotency_key, {"workspace": workspace, **body},
                          lambda: workspace_admin(ctx, "create_workspace_token", body, False, workspace),
                          keep=apiguard.token_replayed)

    # --- the instances of a workspace made from a template and deleted when they are neutralized copies (Carlo,
    # 07/12/2026: an IT agent makes test instances for other agents and deletes them when they are done): the page's
    # New instance and Remove (app.instance_tool_act), as POST /api/v1/workspaces/{workspace}/instances and
    # /api/v1/instances/{server}/delete

    def instance_need(ctx: Context, op: str) -> None:
        """need(), its refusal in the access log too (NIS 2: every call of these tools, refused ones included)."""
        try:
            need(ctx, op)
        except ToolError as exc:
            request = getattr(ctx.request_context, "request", None)
            ip = (getattr(getattr(request, "client", None), "host", "") or "") if request is not None else ""
            access_log.record("action", "token", caller(ctx), ip, f"refused: {op}: {exc}"[:300], status=403)
            raise

    def instance_kept(answer: dict) -> dict:
        """What the idempotency keys keep of an answer with its job inside: the job's id and the rest as it is."""
        return {"id": (answer.get("job") or {}).get("id"), **{k: v for k, v in answer.items() if k != "job"}}

    async def instance_tool(ctx: Context, op: str, wait_seconds: int, **kwargs) -> dict:
        instance_need(ctx, op)
        if api.get("instance_tools") is None:
            raise ToolError(f"This OmniaCLI does not {op.replace('_', ' ')} through MCP")
        request = getattr(ctx.request_context, "request", None)
        ip = (getattr(getattr(request, "client", None), "host", "") or "") if request is not None else ""
        code, data = await api["instance_tools"](op, as_principal(ctx), ip, source_of(ctx), **kwargs)
        if code >= 400:
            raise ToolError(f"{data.get('code') or apiv1.code_of(code)}: {data.get('error') or 'Refused'}")
        job = jobs.get(str(data.get("job") or "")) if data.get("job") else None
        if job is not None:
            await _wait(job, wait_seconds)
            data = {**data, "job": job_dict(ctx, job, tail=30)}
        return data

    @server.tool()
    async def create_instance(workspace: str, instance: str, template: str, ctx: Context,
                              values: dict[str, str] | None = None, dry_run: bool = True, wait_seconds: int = 0,
                              idempotency_key: str = "") -> dict:
        """(admin token; a workspace's token in its own workspace) Make a new
        instance of a workspace, production and test, from a template of this
        machine (e.g. odoo-18-wireguard), as the workspace's New instance with
        the same checks and refusals. FIRST with dry_run=true (the default):
        checked only, nothing made; the answer names its server
        (<workspace>-<instance>) and the template. Then dry_run=false: the
        answer is the job (get_job). instance: 1-32 a-z 0-9 -; values: the
        template's fields {name: value} (left out: their defaults). Never a
        CI's token, one limited to some servers nor one of neutralized copies only
        (restore_new_instance makes copies, with template). idempotency_key:
        the same key with the same arguments within 24 hours answers the same
        job. Example: create_instance(workspace="acme", instance="qa1",
        template="odoo-18")."""
        body = {"instance": instance, "template": template, "values": dict(values or {})}
        if dry_run:
            return await instance_tool(ctx, "create_instance", 0, workspace=workspace, body=body, dry_run=True)
        return await once(ctx, "create_instance", idempotency_key, {"workspace": workspace, **body},
                          lambda: instance_tool(ctx, "create_instance", wait_seconds, workspace=workspace, body=body,
                                                dry_run=False),
                          keep=instance_kept, whole=True)

    @server.tool()
    async def delete_instance(server_name: str, ctx: Context, dry_run: bool = True, confirm: str = "",
                              wait_seconds: int = 0, idempotency_key: str = "") -> dict:
        """(admin token; a workspace's token for its workspace's copies; a
        token of neutralized copies only too) Delete a NEUTRALIZED COPY of a
        workspace that restore_new_instance made new from a backup (marked so
        in its instance.json), as the workspace's Remove does: its containers,
        networks, volumes, database and folder, then its server. A production
        (restored neutralized too: still the customer's), a test, a staging,
        a copy made before this release or any instance without the mark is
        refused, whatever the token, and so is a copy other servers follow:
        a person deletes those with Remove on the page. Never a CI's token.
        FIRST with dry_run=true (the default): what would be deleted, and what
        is kept (its backups: the page's Remove keeps them). Then, once the
        user agreed, dry_run=false with confirm=<server name>: the answer is
        the job (get_job). Both calls are in the access log. Example:
        delete_instance(server_name="acme-qa1") then
        delete_instance(server_name="acme-qa1", dry_run=false,
        confirm="acme-qa1")."""
        instance_need(ctx, "delete_instance")
        instance(server_name, "production", ctx)
        if dry_run:
            return await instance_tool(ctx, "delete_instance", 0, server=server_name, dry_run=True)
        return await once(ctx, "delete_instance", idempotency_key, {"server_name": server_name, "confirm": confirm},
                          lambda: instance_tool(ctx, "delete_instance", wait_seconds, server=server_name,
                                                dry_run=False, confirm=confirm),
                          keep=instance_kept, whole=True)

    server.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        # the bearer token already stops what DNS rebinding protection is for,
        # and it would refuse every Host but localhost behind a reverse proxy
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    manager = server.session_manager
    from mcp.server.streamable_http_manager import StreamableHTTPASGIApp

    endpoint = StreamableHTTPASGIApp(manager)

    class Guarded:
        """The MCP endpoint behind the bearer token check (an ASGI app: a
        plain function would be taken by Starlette for a request handler)."""

        async def __call__(self, scope, receive, send):
            headers = dict(scope.get("headers") or [])
            scheme, _, token = headers.get(b"authorization", b"").decode(errors="replace").partition(" ")
            name = authenticator.token_name(token.strip()) if scheme.lower() == "bearer" else None
            if name is not None and api.get("token_off") is not None and api["token_off"](name):
                # a token of a workspace passed to its central panel (AD-018 slice 5): it calls the central only
                name = None
            ip = (scope.get("client") or ("",))[0]
            role, workspace, who, kind = settings.token_role(name or ""), settings.token_workspace(name or ""), "", "mcp"
            link = authenticator.link_name(token.strip()) if scheme.lower() == "bearer" and name is None else None
            delegated, scope_value = None, headers.get(b"x-omniacli-scope")
            if link is not None and link in settings.links and scope_value is not None:
                # a token of a workspace hosted here, through its home (AD-014 §6): only from that home's link
                delegated = api["delegated"](link, scope_value.decode(errors="replace")) if api.get("delegated") else None
                if delegated is None:
                    access_log.record("failed", "link", link, ip, "a delegated scope refused: /mcp")
                    await JSONResponse({"error": "A workspace's scope is taken from the link of the machine of that "
                                                 "workspace only"}, status_code=403)(scope, receive, send)
                    return
            if delegated is not None:
                role = min(delegated["role"], settings.links[link].role, key=ACCESS_ROLES.index)
                who, workspace, kind = f"token {delegated['person']}", delegated["ws"], "link"
                # in the access log the home's link acting for the token (AD-014 §5)
                name = link
            elif link is not None and link in settings.links:
                # another OmniaCLI's MCP, for one of its tokens: the link's
                # role, capped by the token's there
                role = settings.links[link].role
                cap = headers.get(b"x-omniacli-role-cap", b"").decode(errors="replace")
                if cap in ACCESS_ROLES and ACCESS_ROLES.index(cap) < ACCESS_ROLES.index(role):
                    role = cap
                on_behalf = headers.get(b"x-omniacli-user", b"").decode(errors="replace")
                who = f"link {link}" + (f" ({on_behalf})" if _ON_BEHALF.fullmatch(on_behalf) else "")
                name, workspace, kind = who, "", "link"
            wrong_resource = name is not None and oauth is not None and not oauth["audience"](scope, name)
            if name is None or wrong_resource:
                given = scheme.lower() == "bearer" and bool(token.strip())
                access_log.record("failed", "mcp", "", ip, f"{scope.get('method', '')} /mcp"
                                  + (": an OAuth token of another resource" if wrong_resource else ""))
                # where an OAuth client learns how to get a token (RFC 9728, MCP authorization)
                challenge = oauth["challenge"](scope, "invalid_token" if given else "") if oauth else "Bearer"
                response = JSONResponse({"error": "A bearer token is required: a token of the token page, "
                                                  "or one of OAuth (see the WWW-Authenticate header)"},
                                        status_code=401, headers={"WWW-Authenticate": challenge})
                await response(scope, receive, send)
                return
            # read the body to log its method, then hand it on unchanged
            chunks, more = [], True
            while more:
                message = await receive()
                if message["type"] != "http.request":
                    break
                chunks.append(message.get("body", b""))
                more = message.get("more_body", False)
            body = b"".join(chunks)
            server = _rpc_server(body)
            if guard is not None and kind == "mcp":
                # the rate limit of the token, as on the REST API: a call of a tool that changes something is a write
                write = any(t in WRITE_TOOLS for t in _rpc_tools(body))
                refused = guard.limiter.refusal(name, write)
                if refused is not None:
                    access_log.record("mcp", kind, name, ip, f"refused, rate limit: {_rpc_summary(body)}"[:300],
                                      role=role, server=server, status=429)
                    response = JSONResponse(refused.body(), status_code=429, headers=refused.headers)
                    await response(scope, receive, send)
                    return
            access_log.record("mcp", kind, name, ip, _rpc_summary(body) or f"{scope.get('method', '')} /mcp",
                              role=role, server=server,
                              workspace=workspace or (settings.workspace_of(server) if server else "") or "",
                              **({"on_behalf": who} if delegated is not None else {}))
            if kind == "mcp" and api.get("placed") and server and not set(_rpc_tools(body)) & HOME_TOOLS:
                # an instance of this machine's workspace placed on another machine: its tools are asked there
                # (AD-014 §6), with the same scope; None: it is here
                answered = await api["placed"](name, role, server, body)
                if answered is not None:
                    # in the access log here once (above), and there as the link acting for the token
                    status_code, content_type, raw = answered
                    await Response(raw, status_code=status_code, media_type=content_type)(scope, receive, send)
                    return
            _ROLE.set(role)
            _SCOPE.set(workspace)
            _DELEGATED.set(delegated is not None)
            # a CI's token: through its home (delegated), or of this machine (for the list of tools only: ci_of reads
            # this machine's tokens' mark itself)
            _CI.set(bool(delegated.get("ci")) if delegated is not None
                    else bool(kind == "mcp" and settings.token_ci(name)))
            # the mark of neutralized copies only: by the home's scope, or by a link for its token (NEUTRAL_HEADER)
            _NEUTRAL.set(bool(delegated.get("neutralized_only")) if delegated is not None
                         else kind == "link" and headers.get(NEUTRAL_HEADER.encode()) == b"1")
            _LIMITED.set(bool(kind == "mcp" and settings.token_servers(name)))
            # a token of this machine's token page (not a link, not an OAuth grant, not one carried by a link): the
            # only caller of the tools that make a workspace or a token (WORKSPACE_ADMIN_TOOLS)
            _PLAIN.set(bool(kind == "mcp" and delegated is None and name in settings.tokens
                            and settings.oauth_grant(name) is None))
            _FOUND.set(delegated)
            _GRANT.set(settings.token_grant(name) if kind == "mcp" else _delegated_grant(delegated, role))
            if delegated is not None and delegated.get("token_servers"):
                # a token of some servers only, of a workspace whose people a central panel serves (AD-018 slice 2)
                _GRANT.set((_GRANT.get() or capabilities.Grant(role, frozenset(capabilities.PRESETS[role])))
                           .narrowed(servers=delegated["token_servers"]))
            _WHO.set(who)
            sent = False

            async def replay():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await endpoint(scope, replay, send)

    return Route("/mcp", endpoint=Guarded(), methods=["GET", "POST", "DELETE"]), manager


def _delegated_grant(found: dict | None, role: str):
    """The capabilities.Grant of a token of a workspace hosted here, from its home's scope (None: its role)."""
    if not found or found.get("grant") is None:
        return None
    grant = found["grant"]
    servers = grant.get("servers")
    return capabilities.Grant(grant.get("role") or role, frozenset(c for c in grant.get("capabilities") or []
                                                                   if c in capabilities.PRESETS[role]),
                              None if servers is None else frozenset(servers))
