# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The MCP interface: monitor the servers, update a test instance, and
describe an instance so that a client can rebuild its development setup.

Served at /mcp (streamable HTTP, stateless, JSON responses) for clients with
a bearer token from auth.tokens. Needs the mcp SDK, which needs Python 3.10:
without it OmniaCLI runs without /mcp.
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
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import ops, plugins
from .accesslog import AccessLog
from .auth import ROLES as ACCESS_ROLES
from .auth import Authenticator
from .config import ConfigError, Instance, Settings, server_to_dict
from .jobs import FINISHED, Job, JobFailed, JobManager, filter_jobs
from .linkread import LinkReader, LinkReadError, filter_job_rows
from .links import LinkClients
from .logtail import last_lines
from .metrics import Sampler
from .scheduler import AutoUpdater
from .virtualmachines import MachineRefused

MAX_WAIT = 600  # seconds a tool may wait for its job
_RECORD = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d+ \d+ (\w+) ")

INSTRUCTIONS = """OmniaCLI deploys services (Odoo and the other types of its plugins) from git.
Each server is one environment, its stage production, test, develop or demo;
a test or develop server names its production (parent), into which its
commits are merged; a demo server (Odoo) has none, its database is made
again from nothing at the times of its demo cron. A production's one
instance is its role "production", a test, develop or demo server's its role
"test" (a server of before may hold both).
Naming a production with role "test" reaches its only test server; a test
or develop server with role "production" reaches its production. Read with list_servers,
server_status, read_log, list_jobs, get_job, pending_updates. The only action
is update_test (git pull and the install of a new signed package, what the
server's type does after a pull, restart of the test instance). dev_setup describes an instance (repositories,
branches, commits, backups, and what its type tells) so that you can rebuild
it locally; for the data, download a backup zip with an HTTP GET to the
server's base URL + its path, with the same Authorization: Bearer header.
backup_test makes a fresh backup of a test instance. With an admin token, backup backs up any
instance (production too) and list_backups lists an instance's backups, each
with the path to download it; these two and dev_setup also reach the draft
servers (complete ones) with an admin token. read_server gives a
server's whole configuration and add_draft_server adds a server as a draft:
an administrator makes it live from the web interface (Test & activate).
With an admin token, the virtual machines of OmniaCLI (its Virtual machines
page): list_machines (state, commands), machine_action (start, shutdown,
restart, poweroff), run_machine_command (one of a machine's named commands)
and run_machine_script (a program of the machine by its path, once). Each is
a job of the machine, queued behind its other jobs: a command on a stopped
machine starts it first, and it is shut down after 10 minutes with no
command. Follow a job with
get_job; it fails when the program exits with a code other than 0.
Other OmniaCLI instances linked to this one (its Links page): list_links
names them; list_servers, read_log, list_jobs and get_job read one of them
with link set to its name, and this instance without it. The other tools
work on this instance only."""


def _instructions() -> str:
    """The core's instructions, then what each plugin tells of its type."""
    helps = [p.mcp_help.strip() for p in plugins.registry().plugins.values() if p.mcp_help.strip()]
    return "\n\n".join([INSTRUCTIONS, *helps])

# the role an MCP token needs for a tool; the others: any token
TOOL_ROLES = {"update_test": "developer", "backup_test": "developer",
              "backup": "admin", "list_backups": "admin",
              "read_server": "admin", "add_draft_server": "admin",
              # as the Virtual machines page: admins only
              "list_machines": "admin", "machine_action": "admin",
              "run_machine_command": "admin", "run_machine_script": "admin"}
# the role of the token of the request being served, for the list of tools
_ROLE = contextvars.ContextVar("omniacli_mcp_role", default="user")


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


def _job_dict(job: Job, tail: int = 0) -> dict:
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


def create_mcp(settings: Settings, jobs: JobManager, updater: AutoUpdater, sampler: Sampler,
               authenticator: Authenticator, access_log: AccessLog, add_draft,
               machines_of=None, machine_job=None,
               link_clients: LinkClients | None = None) -> tuple[Route, object]:
    """The /mcp route and the session manager to run in the app's lifespan.
    add_draft(name, data): the app's own way to add a draft server.
    machines_of() and machine_job(name, what, source, payload, user): the
    Virtual machines page's own (app.machine_job), raising MachineRefused.
    link_clients: the app's own, for the tools that read a link."""
    # no subscriptions/listen: the tools never change while OmniaCLI runs, and
    # a client would keep that answer open for as long as it runs, which held
    # every stop of OmniaCLI; without it the client is told not to ask it
    server = MCPServer(name="OmniaCLI", instructions=_instructions(), subscriptions=False)

    def caller(ctx: Context) -> str:
        # the route checked this very header before the request got here
        _, _, token = (ctx.headers or {}).get("authorization", "").partition(" ")
        return authenticator.token_name(token.strip()) or "unknown"

    def allowed(tool: str, role: str) -> bool:
        return ACCESS_ROLES.index(role) >= ACCESS_ROLES.index(TOOL_ROLES.get(tool, "user"))

    def need(ctx: Context, tool: str) -> None:
        role = settings.token_role(caller(ctx))
        if not allowed(tool, role):
            raise ToolError(f"{tool} needs an MCP token with role {TOOL_ROLES[tool]}; this one is {role}")

    every_tool = server.list_tools

    async def list_tools():
        """Only the tools the caller's token may use."""
        role = _ROLE.get()
        return [t for t in await every_tool() if allowed(t.name, role)]
    server.list_tools = list_tools

    def instance(name: str, role: str, ctx: Context | None = None) -> Instance:
        """An instance of an active server; with ctx of an admin token, also
        of a draft (to rebuild it locally and to back it up)."""
        drafts = ctx is not None and settings.token_role(caller(ctx)) == "admin"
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

    def linked(name: str, ctx: Context) -> LinkReader:
        """A link, read with the lower of the token's role and the link's own:
        the role the other instance gave the link is what opens it."""
        link = settings.link_targets.get(name)
        if link is None or link_clients is None:
            raise ToolError(f"No link {name}")
        who = caller(ctx)
        return LinkReader(link_clients, link, who, settings.token_role(who))

    async def of_link(reading):
        try:
            return await reading
        except LinkReadError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def list_links(ctx: Context) -> list[dict]:
        """The other OmniaCLI instances linked to this one: name, and the
        version and the role you get there (the lower of your token's and the
        link's), or the error of one that does not answer. Read one with the
        link argument of list_servers, read_log, list_jobs and get_job."""
        async def one(name: str) -> dict:
            try:
                return {"name": name, **await linked(name, ctx).info()}
            except LinkReadError as exc:
                return {"name": name, "error": str(exc)}
        return list(await asyncio.gather(*(one(name) for name in settings.link_targets)))

    @server.tool()
    async def list_servers(ctx: Context, link: str = "") -> list[dict]:
        """Every configured server: type (odoo...), status (active or draft),
        stage (production, test, develop, demo), parent (the production of a
        test or develop server), demo (a demo server's cron, modules,
        demo_data, language), children (a production's test and develop
        servers), its instances with what its plugin tells (Odoo: database)
        and how the service is restarted, and the drafts' problems (or a
        missing plugin). With link, the active servers of that linked
        instance (list_links), with whether each runs."""
        if link:
            return await of_link(linked(link, ctx).servers())
        return [
            {
                "name": srv.name, "type": srv.type, "status": srv.status, "incomplete": srv.error,
                "stage": srv.stage, "parent": srv.parent,
                "demo": srv.demo.to_dict() if srv.demo else None,
                "children": [c.name for c in settings.children(srv.name)],
                "instances": {
                    role: {**i.plugin.describe(i), "restart": i.restart.type,
                           "service": i.restart.service or None,
                           "repositories": [r.name for r in i.repositories]}
                    for role, i in srv.instances.items()
                },
            }
            for srv in settings.servers.values()
        ]

    @server.tool()
    async def server_status(server_name: str) -> dict:
        """State of an active server's instances: repositories (branch, last
        commit), whether Odoo runs, CPU and memory, auto update, running job,
        and its last jobs; its stage, parent and children as list_servers."""
        srv = settings.servers.get(server_name)
        if srv is None or not srv.active:
            raise ToolError(f"No active server {server_name}")
        result = {"stage": srv.stage, "parent": srv.parent,
                  "demo": srv.demo.to_dict() if srv.demo else None,
                  "children": [c.name for c in settings.children(srv.name)]}
        for role, inst in srv.instances.items():
            repos = await asyncio.gather(*(ops.repository_status(r) for r in inst.repositories))
            series = sampler.series(inst.key)
            odoo = None
            if inst.restart.type == "process":
                pid = ops.managed_pid(inst)
                odoo = {"started_by": "OmniaCLI", "running": pid is not None, "pid": pid}
            result[role] = {
                **inst.plugin.describe(inst),
                "repositories": {r.name: s for r, s in zip(inst.repositories, repos)},
                "odoo": odoo or {"started_by": f"{inst.restart.type} {inst.restart.service}"},
                "load": series[-1] if series else None,
                "load_measured_on": sampler.source.get(inst.key),
                "auto_update": {"enabled": inst.auto_update.enabled,
                                "window": inst.auto_update.window_label(),
                                "last_check": updater.state.get(inst.key)},
                "job_running": jobs.is_busy(inst.key),
            }
        result["last_jobs"] = [_job_dict(j) for j in filter_jobs(jobs.recent(len(jobs.jobs)), server_name)[:5]]
        return result

    @server.tool()
    async def pending_updates(server_name: str, role: str = "test") -> dict:
        """Commits on the remotes not yet pulled, per repository (runs git fetch),
        and "package <name> <version>": 1 when a newer signed package is published."""
        try:
            return await ops.pending_updates(instance(server_name, role))
        except JobFailed as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    async def read_log(server_name: str, ctx: Context, role: str = "test", lines: int = 200,
                       errors_only: bool = False, link: str = "") -> dict:
        """The last lines of an instance's Odoo log; errors_only keeps the
        ERROR and CRITICAL records with their tracebacks. With link, of a
        server of that linked instance (list_links)."""
        count = min(max(lines, 1), 5000)
        # read more when filtering, so that errors_only still finds some
        wanted = count * (10 if errors_only else 1)
        if link:
            read = await of_link(linked(link, ctx).log(server_name, role, wanted))
            if errors_only:
                read = _errors_only(read)
            return {"link": link, "lines": read[-count:]}
        inst = instance(server_name, role)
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
    async def list_jobs(ctx: Context, server_name: str = "", query: str = "", limit: int = 20,
                        link: str = "") -> list[dict]:
        """The last jobs, newest first, of a server and/or containing every
        word of query (title, started by, error, server/role). With link, of
        that linked instance (list_links), among its last 200."""
        if link:
            rows = await of_link(linked(link, ctx).jobs())
            return filter_job_rows(rows, server_name, query)[:min(max(limit, 1), 200)]
        found = filter_jobs(jobs.recent(len(jobs.jobs)), server_name, query)
        return [_job_dict(j) for j in found[:min(max(limit, 1), 200)]]

    @server.tool()
    async def get_job(job_id: str, ctx: Context, tail: int = 200, link: str = "") -> dict:
        """A job with the last lines of its log; with link, of that linked
        instance (list_links)."""
        if link:
            return await of_link(linked(link, ctx).job(job_id, min(max(tail, 1), 5000)))
        job = jobs.get(job_id)
        if job is None:
            raise ToolError(f"No job {job_id}")
        return _job_dict(job, tail=min(max(tail, 1), 5000))

    @server.tool()
    async def update_test(server_name: str, ctx: Context, wait_seconds: int = 0) -> dict:
        """Update the test instance: git pull of every repository and the
        install of a new published package, update of the changed modules, restart. Waits up to wait_seconds (max 600) for
        the job; follow it with get_job otherwise."""
        need(ctx, "update_test")
        inst = instance(server_name, "test")
        job = jobs.submit(f"Git pull and restart {inst.key}", [inst.key], f"mcp: {caller(ctx)}",
                          lambda job: ops.pull_restart(job, inst))
        await _wait(job, wait_seconds)
        return _job_dict(job, tail=50)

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
                          f"mcp: {caller(ctx)}", action)
        await _wait(job, wait_seconds)
        return _job_dict(job, tail=20)

    def backups_of(inst: Instance, limit: int) -> list[dict]:
        """The instance's backup zips, newest first, with their download path."""
        folder = settings.backup_dir / inst.server / inst.role
        found = sorted(folder.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True) \
            if folder.is_dir() else []
        return [{"file": p.name, "size": p.stat().st_size, "time": int(p.stat().st_mtime),
                 "download": f"/backups/{inst.server}/{inst.role}/{p.name}"} for p in found[:limit]]

    @server.tool()
    async def backup_test(server_name: str, ctx: Context, wait_seconds: int = 0,
                          options: dict | None = None) -> dict:
        """Back up the database and filestore of a test instance; the result
        gives the path to download the zip (GET with the same bearer token).
        options: the plugin's backup choices, Odoo {"no_filestore": true}
        for the database only, {"no_binaries": true} with the binary
        columns emptied (those ticked in the instance's last backup dialog,
        or "binary_columns": ["table.column", ...])."""
        need(ctx, "backup_test")
        return await backup_job(instance(server_name, "test"), ctx, wait_seconds, options)

    @server.tool()
    async def backup(server_name: str, role: str, ctx: Context, wait_seconds: int = 0,
                     options: dict | None = None) -> dict:
        """(admin token) Back up the database and filestore of an instance,
        production or test (a test or develop server with role production:
        its production's). Waits up to wait_seconds (max 600); the finished
        job's result gives the path to download the zip: an HTTP GET to the
        server's base URL + that path, with the same Authorization: Bearer
        header. options: the plugin's backup choices, Odoo
        {"no_filestore": true} for the database only, {"no_binaries": true}
        with the binary columns emptied (those ticked in the instance's last
        backup dialog, or "binary_columns": ["table.column", ...])."""
        need(ctx, "backup")
        return await backup_job(instance(server_name, role, ctx), ctx, wait_seconds, options)

    @server.tool()
    def list_backups(server_name: str, role: str, ctx: Context, limit: int = 20) -> list[dict]:
        """(admin token) An instance's backups, newest first: file, size,
        time (Unix) and the path to download it (HTTP GET to the server's base
        URL + that path, with the same Authorization: Bearer header)."""
        need(ctx, "list_backups")
        return backups_of(instance(server_name, role, ctx), min(max(limit, 1), 200))

    @server.tool()
    def read_server(server_name: str, ctx: Context) -> dict:
        """(admin token) The whole configuration of a server, active or
        draft, as the web form saves it: status, type, and per instance (production,
        test) database, odoo_config, log_file, venv_bin, restart, repositories,
        auto_update, update_modules, odoo_bin, run_as, http_port, domain. A draft saved
        incomplete has error, which says what is missing."""
        need(ctx, "read_server")
        srv = settings.servers.get(server_name)
        if srv is None:
            raise ToolError(f"No server {server_name}")
        data = {"name": srv.name, **server_to_dict(srv)}
        if srv.error:
            data["error"] = srv.error
        return data

    @server.tool()
    async def add_draft_server(server_name: str, ctx: Context, production: dict | None = None,
                               test: dict | None = None, stage: str = "", parent: str = "",
                               demo: dict | None = None) -> dict:
        """(admin token) Add a new server as a draft: it is not live, has no
        actions and no auto update until an administrator runs Test & activate
        on the web interface. One environment: a production gives production,
        a test or develop server gives test, its stage ("test" when left out,
        or "develop") and parent (its production's server name); a demo
        server (Odoo 18 to 20) gives test, stage "demo", no parent, and demo:
        {cron, modules (a list), demo_data, language}. production and test
        take the fields read_server gives. A draft may be saved
        incomplete: then the answer has error, which says what to fix on the
        web form."""
        need(ctx, "add_draft_server")
        if production and test:
            raise ToolError("Give production or test, not both: each server is one environment; "
                            "add the test as a server of its own, with parent the production")
        data = {role: value for role, value in (("production", production), ("test", test)) if value}
        if not data:
            raise ToolError("Give production or test")
        if production and (stage not in ("", "production") or parent):
            raise ToolError("A production has no parent, and its stage is production")
        if test:
            data["stage"] = stage or "test"
            if parent:
                data["parent"] = parent
        if demo is not None:
            if data.get("stage") != "demo":
                raise ToolError("demo settings are for a demo server only: give test and stage demo")
            data["demo"] = demo
        try:
            srv = await add_draft(server_name, data)
        except ConfigError as exc:
            raise ToolError(str(exc)) from exc
        result = {"name": srv.name, **server_to_dict(srv)}
        if srv.error:
            result["error"] = srv.error
        return result

    async def machine_tool(ctx: Context, tool: str, name: str, what: str, wait_seconds: int,
                           payload: dict | None = None) -> dict:
        need(ctx, tool)
        if machine_job is None:
            raise ToolError("This OmniaCLI has no virtual machines")
        try:
            job = await machine_job(name, what, f"mcp: {caller(ctx)}", payload, caller(ctx))
        except MachineRefused as exc:
            raise ToolError(str(exc)) from None
        await _wait(job, wait_seconds)
        return _job_dict(job, tail=50)

    @server.tool()
    async def list_machines(ctx: Context) -> list[dict]:
        """(admin token) The virtual machines: type, state (stopped,
        running, ...), ready (it takes commands), busy (a job of it runs),
        error (why it cannot be used), its commands (name, label, script,
        args, timeout), can_run, can_poweroff, account (the user its commands
        run as; empty: none saved, they fail)."""
        need(ctx, "list_machines")
        if machines_of is None:
            return []
        try:
            return await machines_of()
        except MachineRefused as exc:
            raise ToolError(str(exc)) from None

    @server.tool()
    async def machine_action(machine: str, action: str, ctx: Context, wait_seconds: int = 0) -> dict:
        """(admin token) start, shutdown, restart or poweroff a virtual
        machine, as a job of it. A shutdown or restart first waits until it
        has been running its minimum time (a VirtualBox VM: 180 s by
        default); poweroff is at once. Waits up to wait_seconds (max 600)
        for the job; follow it with get_job otherwise."""
        return await machine_tool(ctx, "machine_action", machine, action, wait_seconds)

    @server.tool()
    async def run_machine_command(machine: str, command: str, ctx: Context, wait_seconds: int = 0) -> dict:
        """(admin token) Run one of a virtual machine's named commands
        (list_machines gives them), as a job of it: a stopped machine is
        started first, and shut down after 10 minutes with no command. Its output is the job's log;
        it fails when the program exits with a code other than 0. Waits up
        to wait_seconds (max 600); follow it with get_job otherwise."""
        return await machine_tool(ctx, "run_machine_command", machine, "run", wait_seconds,
                                  {"command": command})

    @server.tool()
    async def run_machine_script(machine: str, script: str, ctx: Context, args: str = "",
                                 timeout: int = 3600, wait_seconds: int = 0) -> dict:
        """(admin token) Run a program or script of a virtual machine once,
        by its full path in the machine; args one line split as a shell
        does; timeout in seconds (1 to 86400). As run_machine_command
        otherwise."""
        return await machine_tool(ctx, "run_machine_script", machine, "script", wait_seconds,
                                  {"script": script, "args": args, "timeout": timeout})

    @server.tool()
    async def dev_setup(server_name: str, ctx: Context, role: str = "test") -> dict:
        """What is needed to rebuild an instance locally: every repository
        (remote URL, branch, commit), the backups, and what the server's type
        tells (Odoo: Odoo and Python versions, the addons_path as repository
        folders, the Odoo config options without secrets nor server paths).
        Of an active server; with an admin token, of a draft too."""
        inst = instance(server_name, role, ctx)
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
            ip = (scope.get("client") or ("",))[0]
            if name is None:
                access_log.record("failed", "mcp", "", ip, f"{scope.get('method', '')} /mcp")
                response = JSONResponse({"error": "A bearer token from auth.tokens is required"},
                                        status_code=401, headers={"WWW-Authenticate": "Bearer"})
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
            access_log.record("mcp", "mcp", name, ip, _rpc_summary(body) or f"{scope.get('method', '')} /mcp")
            _ROLE.set(settings.token_role(name))
            sent = False

            async def replay():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await endpoint(scope, replay, send)

    return Route("/mcp", endpoint=Guarded(), methods=["GET", "POST", "DELETE"]), manager
