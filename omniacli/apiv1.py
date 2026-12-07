# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The REST API for scripts and CI (README, REST API): the shapes of its
answers and bodies, with their descriptions for the OpenAPI document; the
list of its routes and of the MCP tools that do the same (V1_TOOLS: a v1
action without its MCP tool fails tests/test_api_v1.py). The routes are in
app.py, a thin layer over what the pages and MCP call; the rules they share
with MCP are in apiguard.py."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

PREFIX = "/api/v1"
TITLE = "OmniaCLI REST API"
VERSION = "1"
DESCRIPTION = (
    "A small, stable API for scripts and CI: the instances and their state, the jobs and their logs, the backups, "
    "and the actions (start, stop, restart, update the code, go back to a deploy, make a staging), each answered "
    "with the job to follow; for the machine's admin tokens, the handover of a workspace to a customer's OmniaCLI "
    "(prepare it here, receive it and switch it there) and the move of an instance to another machine and its "
    "return, each step with `confirm` = the name, never a CI token's. Authenticate with "
    "`Authorization: Bearer <token>`: a token made on Settings › Users › API and AI assistants (or on a "
    "workspace's page), the same token as for MCP at /mcp. Its level is its role: "
    "`user` reads; `developer` also acts on the tests and the stagings; `admin` also acts on a production, each "
    "call with `confirm` = the server's name. A token marked CI never acts on a production: a production is "
    "updated by hand only. Every write is in the access log with the token's name. At most 600 reads and 60 "
    "writes a minute per token (429 with Retry-After). A POST with an `Idempotency-Key` header answered once "
    "answers the same (the same job) for 24 hours; the same key with another body is a 409. Errors are "
    '`{"error": {"code": "...", "message": "..."}}` with a stable code.')

# what each action of /api/v1 is as an MCP tool (the same rules): a test fails when one is missing
V1_WORKSPACE_TOOLS = {
    ("GET", "/api/v1/instances"): ("list_servers",),
    ("GET", "/api/v1/instances/{server}/{role}"): ("server_status",),
    ("GET", "/api/v1/jobs"): ("list_jobs",),
    ("GET", "/api/v1/jobs/{job_id}"): ("get_job",),
    ("GET", "/api/v1/jobs/{job_id}/log"): ("job_log",),
    ("GET", "/api/v1/instances/{server}/{role}/backups"): ("list_backups",),
    ("POST", "/api/v1/instances/{server}/{role}/backups"): ("backup", "backup_test"),
    ("GET", "/api/v1/instances/{server}/{role}/backups/{file}"): ("list_backups",),
    ("POST", "/api/v1/instances/{server}/{role}/start"): ("start_instance",),
    ("POST", "/api/v1/instances/{server}/{role}/stop"): ("stop_instance",),
    ("POST", "/api/v1/instances/{server}/{role}/restart"): ("restart_instance",),
    ("POST", "/api/v1/instances/{server}/{role}/pull"): ("update_test", "update_production"),
    ("GET", "/api/v1/instances/{server}/{role}/deploys"): ("list_deploys",),
    ("POST", "/api/v1/instances/{server}/{role}/deploys/{deploy_id}/back"): ("deploy_back",),
    ("POST", "/api/v1/instances/{server}/stagings"): ("create_staging",),
    # a local copy of an outside production: its database restored again, test made from it, a branch tried on test
    ("POST", "/api/v1/instances/{server}/production/restore"): ("restore_into_production",),
    ("POST", "/api/v1/instances/{server}/test/copy-production"): ("copy_production_to_test",),
    ("POST", "/api/v1/instances/{server}/test/repositories/{repository}/branch"): ("switch_test_branch",),
    # a repository added to an instance, as «Add a repository» (Carlo, 01/12/2026)
    ("POST", "/api/v1/instances/{server}/repositories"): ("add_repository",),
    # where an instance's backups go off site (AD-016 §16.1): the default of the server or a destination it may use
    ("GET", "/api/v1/instances/{server}/{role}/destination"): ("instance_destination",),
    ("POST", "/api/v1/instances/{server}/{role}/destination"): ("set_instance_destination",),
    # the recovery at a minute of a workspace's production: its state, switched on and off, the days it keeps
    ("GET", "/api/v1/instances/{server}/{role}/pitr"): ("pitr_status",),
    # the monitor of an instance (UX-018, AD-019): its verdict, its tiles and its load over a period
    ("GET", "/api/v1/instances/{server}/{role}/monitor"): ("instance_monitor",),
    # the detail of a row of its slowest pages (AD-019, «Dettaglio di una pagina e profilazione»), as the table
    ("GET", "/api/v1/instances/{server}/{role}/monitor/page"): ("instance_monitor_page",),
    ("POST", "/api/v1/instances/{server}/{role}/pitr/enable"): ("pitr_enable",),
    ("POST", "/api/v1/instances/{server}/{role}/pitr/disable"): ("pitr_disable",),
    ("POST", "/api/v1/instances/{server}/{role}/pitr/settings"): ("set_pitr_days",),
    # the instances of a workspace made and deleted by a token (Carlo, 07/12/2026: an IT agent's test instances): one
    # from a template, one from a database (its template asked or of its version), a neutralized copy deleted
    ("POST", "/api/v1/workspaces/{workspace}/instances"): ("create_instance",),
    ("POST", "/api/v1/workspaces/{workspace}/instances/restore"): ("restore_new_instance",),
    ("POST", "/api/v1/instances/{server}/delete"): ("delete_instance",),
}
# the handover of a workspace to a customer's OmniaCLI and the move of an instance to another machine (AD-008 §9
# step 10, UX-014 A13 and B6): the machine's admin tokens only, never a workspace's (not in WORKSPACE_ROUTES)
V1_MACHINE_TOOLS = {
    ("GET", "/api/v1/workspaces/{workspace}/handover"): ("handover_status",),
    ("POST", "/api/v1/workspaces/{workspace}/handover"): ("prepare_handover",),
    ("POST", "/api/v1/handovers/receive"): ("receive_workspace",),
    ("GET", "/api/v1/handovers/{handover_id}"): ("reception_status",),
    ("POST", "/api/v1/handovers/{handover_id}/switch"): ("switch_workspace",),
    ("GET", "/api/v1/moves/{server}"): ("move_status",),
    ("POST", "/api/v1/moves/{server}"): ("move_instance",),
    ("POST", "/api/v1/moves/{server}/complete"): ("move_instance",),
    ("POST", "/api/v1/moves/{server}/cancel"): ("move_instance",),
    ("POST", "/api/v1/moves/{server}/delete-copy"): ("move_instance",),
    ("POST", "/api/v1/moves/{server}/back"): ("move_back",),
    ("POST", "/api/v1/moves/{server}/back/complete"): ("move_back",),
    ("POST", "/api/v1/moves/{server}/back/cancel"): ("move_back",),
    ("POST", "/api/v1/moves/{server}/back/delete-copy"): ("move_back",),
}
# the protection of this panel (AD-017 slice 7): its nightly sealed backup and its key; the machine's admin tokens
# only, never a workspace's nor a CI's (not in WORKSPACE_ROUTES either)
V1_CENTRAL_TOOLS = {
    ("GET", "/api/v1/central-backup"): ("central_backup_status",),
    ("POST", "/api/v1/central-backup"): ("central_backup_configure",),
    ("POST", "/api/v1/central-backup/key"): ("central_backup_new_key",),
    ("POST", "/api/v1/central-backup/key/confirm"): ("central_backup_confirm_key",),
    ("POST", "/api/v1/central-backup/run"): ("central_backup_run",),
}
# a machine behind NAT managed from a central panel (AD-017 §17.6): its SSH published through a relay, and the
# central's link to it through that relay; the machine's admin tokens only, never a workspace's nor a CI's
V1_RELAY_TOOLS = {
    ("GET", "/api/v1/agent-relay"): ("agent_relay_status",),
    ("POST", "/api/v1/agent-relay"): ("agent_relay_publish",),
    ("POST", "/api/v1/agent-relay/remove"): ("agent_relay_remove",),
    ("POST", "/api/v1/links/{name}/relay"): ("link_relay",),
}
# the identities of a linked machine's workspaces carried to this central panel (AD-018 slices 1-2): the dry run, the
# import with the same hashes and secrets, its undo, this panel as their home; the machine's admin tokens only, never
# a workspace's nor a CI's
V1_IDENTITY_TOOLS = {
    ("GET", "/api/v1/links/{name}/identities"): ("identity_import_status",),
    ("POST", "/api/v1/links/{name}/identities/import"): ("identity_import",),
    ("POST", "/api/v1/links/{name}/identities/delete"): ("identity_import_delete",),
    ("POST", "/api/v1/links/{name}/identities/home"): ("identity_home",),
    # the pass of the machine and its return (AD-018 slice 5), and a new one-time link of a second step
    ("POST", "/api/v1/links/{name}/identities/pass"): ("identity_pass",),
    ("POST", "/api/v1/links/{name}/identities/return"): ("identity_return",),
    ("POST", "/api/v1/links/{name}/identities/factor-link"): ("identity_factor_link",),
    ("POST", "/api/v1/links/{name}/identities/reconcile"): ("identity_reconcile",),
}
# the portal's names and its passkeys' domain (AD-018 slice 3): the customers' portal and the staff's panel, one site
# and one certificate; the RP ID of the passkeys made on them; the machine's admin tokens only
V1_PORTAL_TOOLS = {
    ("GET", "/api/v1/portal"): ("portal_status",),
    ("POST", "/api/v1/portal/publish"): ("portal_publish",),
    ("POST", "/api/v1/portal/passkeys"): ("portal_passkeys",),
    ("POST", "/api/v1/portal/panel-second-factor"): ("portal_panel_second_factor",),
}
# the destinations of the backups (AD-016 §16.1): the machine's default and where each instance's backups go, with
# the destinations' names, kinds and folders (no secret); the machine's admin tokens only, never a workspace's nor a CI's
V1_DESTINATION_TOOLS = {
    ("GET", "/api/v1/destinations"): ("destinations_status",),
    ("POST", "/api/v1/destinations/default"): ("set_default_destination",),
}
# Odoo's profiler of an instance driven from the monitor (AD-019, «Dettaglio di una pagina e profilazione»): its
# profiles hold the customer's data; the machine's admin tokens only, never a workspace's nor a CI's
V1_PROFILING_TOOLS = {
    ("GET", "/api/v1/instances/{server}/{role}/profiling"): ("profiling_status",),
    ("POST", "/api/v1/instances/{server}/{role}/profiling/open"): ("profiling_open",),
    ("POST", "/api/v1/instances/{server}/{role}/profiling/close"): ("profiling_close",),
}
# the destinations of a linked machine kept on this central panel (AD-016 §16.4, slice 4): the switch per link and
# what it keeps, by name and fingerprint (no setting, no secret, no key); the machine's admin tokens only
V1_LINK_DESTINATION_TOOLS = {
    ("GET", "/api/v1/links/{name}/destinations"): ("link_destinations_status",),
    ("POST", "/api/v1/links/{name}/destinations"): ("keep_link_destinations",),
    # a machine that does not answer: its copies read from the destinations kept here (AD-016 §16.5, slice 5)
    ("GET", "/api/v1/links/{name}/copies"): ("link_offsite_copies",),
    # one of them restored on another machine, which reads the destination itself (AD-016 §16.6, slice 6)
    ("POST", "/api/v1/links/{name}/copies/restore"): ("restore_offsite_copy",),
}
# a workspace and a workspace's token made by a token (Carlo, 04/12/2026: an agent drives OmniaCLI with one token per
# workspace): the machine's admin tokens only, never a workspace's, a CI's or one limited to some servers
V1_WORKSPACE_ADMIN_TOOLS = {
    ("POST", "/api/v1/workspaces"): ("create_workspace",),
    ("POST", "/api/v1/workspaces/{workspace}/tokens"): ("create_workspace_token",),
}
V1_TOOLS = {**V1_WORKSPACE_TOOLS, **V1_MACHINE_TOOLS, **V1_CENTRAL_TOOLS, **V1_RELAY_TOOLS, **V1_IDENTITY_TOOLS,
            **V1_PORTAL_TOOLS, **V1_DESTINATION_TOOLS, **V1_PROFILING_TOOLS, **V1_LINK_DESTINATION_TOOLS,
            **V1_WORKSPACE_ADMIN_TOOLS}
# the steps of a move and of its return as MCP's move_instance and move_back name them: what follows move/ (or
# move/back/) in the REST path
MOVE_STEPS = {"prepare": "", "complete": "complete", "cancel": "cancel", "delete_copy": "delete-copy"}
# the routes of the document itself
DOCUMENT_ROUTES = {("GET", "/api/v1/openapi.json"), ("GET", "/api/v1/docs")}

# the code of a refusal by its HTTP status, for the refusals the pages' code gives ({"error": "text"})
CODES = {400: "refused", 401: "unauthorized", 403: "forbidden", 404: "not_found", 405: "method_not_allowed",
         409: "conflict", 422: "invalid_request", 429: "rate_limited", 502: "failed", 503: "unavailable"}


def code_of(status: int) -> str:
    return CODES.get(status, "failed" if status >= 500 else "refused")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErrorDetail(BaseModel):
    code: str = Field(description="A stable code for programs: unauthorized, read_only_token, forbidden, "
                                  "not_found, invalid_request, refused, confirm_required, production_by_hand, "
                                  "production_level_required, machine_token_required, neutralized_only, "
                                  "not_a_neutralized_copy, rate_limited, idempotency_conflict, "
                                  "invalid_idempotency_key, failed")
    message: str = Field(description="What happened and what to do, in English, for a person")


class ErrorAnswer(BaseModel):
    error: ErrorDetail = Field(description="Why the request was refused")


class Repository(BaseModel):
    name: str = Field(description="The repository's name in the instance")
    branch: str = Field(description="The branch the instance follows")


class InstanceRow(BaseModel):
    server: str = Field(description="The server's name: an instance is a server and a role")
    role: str = Field(description="production or test")
    type: str = Field(description="The kind of service (odoo, docker...)")
    state: str = Field(description="running, stopped or unknown")
    busy: bool = Field(description="A job runs on it now")
    workspace: Optional[str] = Field(None, description="The workspace it belongs to, null for none")
    staging_of: Optional[str] = Field(None, description="For a staging: the server of the production it is a copy of")
    stage: str = Field("production", description="What its server is for: production, test or develop")
    parent: Optional[str] = Field(None, description="For a test or develop server: the server of its production, "
                                                    "which its merge goes into")
    by_hand: bool = Field(description="A production (not a staging): updated by hand only, see confirm")
    kind: str = Field("production", description="production, test, staging, or neutralized_copy: restored from a "
                                                "backup and neutralized, not a production (UX-019)")
    version: Optional[str] = Field(None, description="Its Odoo version, when known")
    url: Optional[str] = Field(None, description="The address it answers on, when it has one")
    repositories: List[Repository] = Field(description="Its repositories with their branches")


class InstanceDetail(InstanceRow):
    commits: Dict[str, Optional[str]] = Field(description="The commit checked out in each repository")
    last_jobs: List["JobRow"] = Field(description="Its last five jobs, newest first")


class JobRow(BaseModel):
    id: str = Field(description="The job's id: follow it at /api/v1/jobs/{id}")
    title: str = Field(description="What the job does")
    status: str = Field(description="queued, running, success, failed, stopped or interrupted")
    instances: List[str] = Field(description="The instances it acts on, as server/role")
    source: str = Field(description="Who started it: api: token <name>, mcp: <name>, manual: <user>...")
    created: str = Field(description="When it was asked (ISO 8601, local time)")
    started: Optional[str] = Field(None, description="When it started")
    finished: Optional[str] = Field(None, description="When it ended")
    error: Optional[str] = Field(None, description="Why it failed")
    result: Dict[str, Any] = Field(description="What it produced: a backup's file and download path, "
                                               "a staging's server, warnings")


InstanceDetail.model_rebuild()


class JobLog(BaseModel):
    job: str = Field(description="The job's id")
    status: str = Field(description="The job's status now")
    finished: bool = Field(description="It ended: no more lines will come")
    offset: int = Field(description="The index of the first line given")
    next_offset: int = Field(description="The offset to ask next for the lines that follow")
    lines: List[str] = Field(description="The lines of its log from offset, each with its time")


class Accepted(BaseModel):
    job: JobRow = Field(description="The job started (or, for a repeated Idempotency-Key, the one started then)")
    server: Optional[str] = Field(None, description="For a new staging: the name of its server")
    follow: str = Field(description="Where to follow the job: GET this path")
    log: str = Field(description="Where to read its log from an offset: GET this path")


class BackupRow(BaseModel):
    file: str = Field(description="The backup's file name")
    size: int = Field(description="Its size in bytes")
    time: int = Field(description="When it was made (Unix seconds)")
    kind: str = Field(description="manual, scheduled or pre-update (made before an update)")
    download: str = Field(description="Its download path: GET it with the same token (empty for one only off site)")
    here: Optional[bool] = Field(None, description="false: only off site (bring it back first, on the pages)")
    places: Optional[dict] = Field(None, description="Where it is: {machine: {present}, offsite: [{destination, "
                                                     "label, workspace, state (present, copying, unknown), copied}], "
                                                     "pending (a listing not read yet)}; a person or token of "
                                                     "workspaces reads no name of the machine's destinations")


class DeployRepository(BaseModel):
    name: Optional[str] = Field(None, description="The repository")
    branch: Optional[str] = Field(None, description="Its branch")
    before: Optional[str] = Field(None, description="The commit before the deploy")
    after: Optional[str] = Field(None, description="The commit after it")
    subject: Optional[str] = Field(None, description="The subject of the commit after it")
    author: Optional[str] = Field(None, description="Who wrote the commit after it (none for a deploy recorded "
                                                    "before OmniaCLI kept it)")


class DeployRow(BaseModel):
    id: Optional[str] = Field(None, description="The deploy's id: give it to deploys/{id}/back")
    kind: str = Field(description="deploy; available (a commit a push told of a production, not deployed); failed "
                                  "(a job of the code that failed or was stopped before moving any commit)")
    started: Optional[str] = Field(None, description="When its job started")
    finished: Optional[str] = Field(None, description="When it ended")
    by: str = Field(description="Who or what started it")
    outcome: Optional[str] = Field(None, description="success, failed...")
    current: bool = Field(description="The code is at this deploy now")
    repositories: List[DeployRepository] = Field(description="Each repository's commits before and after")
    unserved: Optional[Dict[str, Any]] = Field(
        None, description="An instance updated without stopping: the time its users were not served, measured "
                          "(seconds, failed and asked of the asks every 100 ms through nginx, how)")


class Deploys(BaseModel):
    deploys: List[DeployRow] = Field(description="The deploys, newest first (the last 100)")
    ci: bool = Field(description="Its CI is on: a push deploys it")


class ActionBody(_Model):
    confirm: Optional[str] = Field(None, description="On a production only: the server's name, given once the "
                                                     "token's owner agreed to this very action")


class BackupBody(_Model):
    confirm: Optional[str] = Field(None, description="Not needed: a backup does not change the instance")
    options: Dict[str, Any] = Field(default_factory=dict,
                                    description="The backup choices of the instance's kind; Odoo: "
                                                "no_filestore (true: the database only), no_binaries (true: "
                                                "the binary columns emptied), binary_columns "
                                                '(["table.column", ...])')


class DeployBackBody(_Model):
    confirm: Optional[str] = Field(None, description="On a production only: the server's name")
    pause: bool = Field(False, description="Switch the instance's CI off first, so a push does not deploy the "
                                           "branch's head again")


class StagingBody(_Model):
    pass


class RestoreIntoBody(_Model):
    file: str = Field("", description="The database to restore: the file name upload_backup answered (the "
                                      "workspace's import area), or with backup_of a backup of that server")
    backup_of: str = Field("", description="Empty: the import area; <server> or <server>/test: a backup of that "
                                           "server of the same workspace, as its list of backups names it")
    confirm: Optional[str] = Field(None, description="The server's name, given once the token's owner agreed to "
                                                     "replace its production's database")
    neutralize: Optional[bool] = Field(None, description="No scheduled actions, no outgoing mail. Required on a "
                                                         "production (true makes it a neutralized copy); on a staging "
                                                         "or a copy true by default. False is refused to a token of "
                                                         "neutralized copies only (neutralized_only)")


class CopyToTestBody(_Model):
    filestore: Literal["share", "copy", "none"] = Field(
        "share", description="The filestore of test: share (hard links to production's), copy (a copy of "
                             "production's) or none (test without attachments)")


class BranchBody(_Model):
    branch: str = Field("", description="The branch of the repository's remote test follows from now")


class AddRepositoryBody(_Model):
    url: str = Field(description="The repository's address over https: https://host/org/repo.git (no user or token "
                                 "in it: the git credentials of the instance or its workspace, none for a public "
                                 "repository; never the machine's own)")
    branch: str = Field(description="The branch production follows (and test, without test_branch)")
    test_branch: str = Field("", description="Another branch for test; empty: the same as production's")
    name: str = Field("", description="The repository's folder in the instance; empty: the last part of the address")
    confirm: Optional[str] = Field(None, description="The server's name, given once the token's owner agreed: required "
                                                     "on a production (not on a staging)")


class WorkspaceBody(_Model):
    name: str = Field(description="The workspace's name: 1-32 lower case letters, digits and -, not starting or "
                                  "ending with -; its instances are named <name>-<instance>")
    label: str = Field("", description="Its label, shown beside the name (at most 100 characters)")
    domain: str = Field("", description="Its domain: its instances answer on <instance>.<domain>; empty: none yet")
    storage: str = Field("", description="The storage of its disk, one of workspaces.storage of the main "
                                         "configuration; empty: the first one, as the form chooses it")
    disk_gb: Optional[float] = Field(None, description="Its disk, in GB: what its instances may take (without it "
                                                       "no instance is made in it)")
    memory_gb: Optional[float] = Field(None, description="The memory its instances may use together, in GB; "
                                                         "null: not limited")
    cpus: Optional[float] = Field(None, description="The CPUs its instances may use together; null: not limited")
    instances: Optional[int] = Field(None, description="How many instances it may have; null: not limited")
    members: Dict[str, str] = Field({}, description="Its people, {user: role} (user, developer or admin): users "
                                                    "of this machine")
    force_disk: bool = Field(False, description="Promise the disk room another workspace was promised, as the "
                                                "form's «force»: it must still fit in the room free now")
    dry_run: bool = Field(True, description="true (the default): checked only, nothing written")


class WorkspaceShown(BaseModel):
    name: str = Field(description="The workspace's name")
    label: str = Field(description="Its label")
    domain: str = Field(description="Its domain, empty for none")
    storage: str = Field(description="The storage of its disk")
    limits: Dict[str, float] = Field(description="Its limits: disk_gb, memory_gb, cpus, instances (those set)")
    members: Dict[str, str] = Field(description="Its people, {user: role}")


class WorkspaceCreated(BaseModel):
    ok: bool = Field(description="true: checked (dry_run) or made")
    dry_run: bool = Field(description="true: nothing was written")
    workspace: WorkspaceShown = Field(description="The workspace, as it is (or would be)")


class WorkspaceTokenBody(_Model):
    name: str = Field(description="The token's name, new on this machine: 1-64 letters, digits, . _ @ -")
    role: str = Field("developer", description="Its level in the workspace: user reads, developer also acts on "
                                               "tests and stagings, admin also on productions (with confirm)")
    ci: bool = Field(False, description="A CI's token: it never acts on a production")
    neutralized_only: bool = Field(False, description="It makes neutralized copies only (UX-019); a token marked so "
                                                      "makes tokens marked so only")
    servers: List[str] = Field([], description="The workspace's servers it reaches; empty: all of them")
    person: str = Field("", description="A person of the workspace it acts for: it may never do more than that "
                                        "person; empty: its level only")
    dry_run: bool = Field(True, description="true (the default): checked only, no token, no value")


class WorkspaceTokenMade(BaseModel):
    ok: bool = Field(description="true: checked (dry_run) or made")
    dry_run: bool = Field(description="true: nothing was made")
    exists: bool = Field(False, description="true in an answer repeated for an Idempotency-Key: the token was made "
                                            "by the first call, and its value is not shown again")
    name: str = Field(description="The token's name, in the access log and in its jobs' «started by»")
    workspace: str = Field(description="The only workspace it reaches")
    role: str = Field(description="Its level in the workspace")
    ci: bool = Field(description="A CI's token: it never acts on a production")
    neutralized_only: bool = Field(description="It makes neutralized copies only")
    servers: List[str] = Field(description="The servers it reaches; empty: all the workspace's")
    person: Optional[str] = Field(None, description="The person it acts for, null for none")
    token: Optional[str] = Field(None, description="Its value, given once (only its hash stays here): "
                                                   "Authorization: Bearer <token> for /mcp and /api/v1. null in a "
                                                   "dry run and in a repeated answer")
    note: Optional[str] = Field(None, description="Why token is null in a repeated answer")


class InstanceBody(_Model):
    instance: str = Field("", description="The new instance's name in the workspace: 1-32 lower case letters, digits "
                                          "and -; its server is <workspace>-<instance>")
    template: str = Field("", description="The template it is made from, a name of Templates (e.g. odoo-18)")
    values: Dict[str, str] = Field({}, description="The template's fields, {name: value}; left out: their defaults")
    dry_run: bool = Field(True, description="true (the default): every check of the page, nothing made")


class InstanceCreated(BaseModel):
    dry_run: bool = Field(description="true: nothing was made")
    workspace: Optional[str] = Field(None, description="The workspace that holds it")
    instance: Optional[str] = Field(None, description="Its name in the workspace")
    server: str = Field(description="Its server's name: <workspace>-<instance>")
    template: str = Field(description="The template it is (or would be) made from")
    template_label: Optional[str] = Field(None, description="The template's label")
    values: Optional[List[str]] = Field(None, description="The names of the fields given (never their values)")
    instances_left: Optional[int] = Field(None, description="How many more the workspace may hold after it; null: "
                                                            "not limited")
    job: Optional[JobRow] = Field(None, description="The job that makes it (dry_run false)")
    follow: Optional[str] = Field(None, description="Where to follow the job: GET this path")
    log: Optional[str] = Field(None, description="Where to read its log from an offset: GET this path")


class RestoreNewBody(_Model):
    file: str = Field("", description="The database: a file name of the workspace's import area (MCP's upload_backup), "
                                  "or with backup_of a backup of that server")
    backup_of: str = Field("", description="Empty: the import area; <server> or <server>/test: a backup of that server "
                                           "of the workspace")
    name: str = Field("", description="The new instance's name; empty: from the database's")
    neutralize: bool = Field(True, description="No scheduled actions, no outgoing mail: a neutralized copy. False "
                                               "makes a production, refused to a token of neutralized copies only")
    staging_of: str = Field("", description="A production of the workspace: a staging of it instead of a new "
                                            "instance (its template, never template)")
    template: str = Field("", description="The template of the new instance instead of the one of the database's "
                                          "version; refused when its Odoo series is not the database's")
    add_repositories: bool = Field(False, description="Add the OCA repositories that have its missing modules")
    allow_missing: bool = Field(False, description="Restore even with modules that have no code here")
    dry_run: bool = Field(True, description="true (the default): the plan only, nothing started")


class DeleteInstanceBody(_Model):
    dry_run: bool = Field(True, description="true (the default): what would be deleted and kept, nothing deleted")
    confirm: Optional[str] = Field(None, description="With dry_run false: the server's name, given once the token's "
                                                     "owner agreed to delete it")


class InstanceDeleted(BaseModel):
    dry_run: bool = Field(description="true: nothing was deleted")
    server: str = Field(description="The copy's server")
    workspace: str = Field(description="Its workspace")
    kind: Optional[str] = Field(None, description="neutralized_copy: the only kind deleted here (one "
                                                     "restore_new_instance made new)")
    removes: Optional[Dict[str, Any]] = Field(None, description="What the deletion removes: compose_projects, "
                                                                "containers, networks, volumes, databases, folder, "
                                                                "records")
    keeps: Dict[str, Any] = Field(description="What it keeps: its backups by role (the page's Remove keeps them)")
    next: Optional[str] = Field(None, description="What to call next")
    job: Optional[JobRow] = Field(None, description="The job that deletes it (dry_run false)")
    follow: Optional[str] = Field(None, description="Where to follow the job: GET this path")
    log: Optional[str] = Field(None, description="Where to read its log from an offset: GET this path")


class ConfirmBody(_Model):
    confirm: Optional[str] = Field(None, description="The name typed, given once the token's owner agreed to this "
                                                     "very action: the instance's server for a move and its return, "
                                                     "the workspace's name for a handover and its switch")


class MoveBody(ConfirmBody):
    link: Optional[str] = Field(None, description="Prepare only: the link of the machine the instance moves to "
                                                  "(GET .../move lists them, with why one cannot hold it)")


class HandoverBody(ConfirmBody):
    instances: List[str] = Field(default_factory=list,
                                 description="The servers of the workspace that pass (GET .../handover lists them, "
                                             "with why one cannot)")


class ReceiveBody(_Model):
    code: str = Field(description="The handover code the provider gave (omniacli-consegna-1.…), in the body: a "
                                  "password, never in a URL")
    dry_run: bool = Field(True, description="true (the default): what arrives and what this machine lacks, read "
                                            "only, nothing changes here or there; false: receive")
    name: Optional[str] = Field(None, description="The workspace's name here, when its own is taken (default: its "
                                                  "own, or <name>-2)")
    disk_gb: Optional[int] = Field(None, description="The workspace's disk here in GB (default: its own)")


class CentralBackupBody(_Model):
    destination: Optional[str] = Field(None, description="A destination of the machine (GET lists them); empty: none")
    time: Optional[str] = Field(None, description="The time of every day it runs, HH:MM in the machine's clock")
    enabled: Optional[bool] = Field(None, description="false: it does not run at night (Run now still does)")


class DefaultDestinationBody(_Model):
    destination: str = Field(description="A destination of the machine (GET /destinations lists them): the backups of "
                                         "the productions that choose none go there from their next one; \"\": "
                                         "none (they stay on the machine only)")
    key_saved: bool = Field(False, description="true: its key is kept out of this machine (a password manager). "
                                               "Needed when its key was never shown here: without it the copies "
                                               "cannot be read back elsewhere")


class InstanceDestinationBody(_Model):
    destination: str = Field(description="A destination the instance may use (GET .../destination lists them): its "
                                         "backups go there from the next one; \"\": the server's default")


class ProfilingBody(_Model):
    minutes: int = Field(description="How long the window of Odoo's profiler stays open: 15 or 30 minutes")
    path: Optional[str] = Field(None, description="The page it is opened for, as the monitor's table gives it "
                                                  "(only remembered with the window)")


class PitrDaysBody(_Model):
    days: int = Field(description="The days the recovery at a minute keeps, 1 to 35: any minute of the last days "
                                  "can be reached. Applied by the next full copy (each night); more days take more "
                                  "disk, the state says how much")


class CentralKeyBody(_Model):
    replace: bool = Field(False, description="true: replace the key there is (the backups made with it open with "
                                             "its passphrase only)")


class CentralConfirmBody(_Model):
    passphrase: str = Field(description="The recovery passphrase the new key's answer gave, typed back (in the body: "
                                        "a password, never in a URL)")


class IdentityConfirmBody(_Model):
    confirm: str = Field(description="The name of the link, typed: the import (or its undo) of that machine's "
                                     "identities")


class IdentityHomeBody(_Model):
    confirm: str = Field(description="The name of the link, typed")
    on: bool = Field(description="true: this panel serves the people of the machine's imported workspaces; false: no "
                                 "more")


class LinkDestinationsBody(_Model):
    confirm: str = Field(description="The name of the link, typed")
    on: bool = Field(description="true: this panel keeps a copy of the machine's backup destinations, with their "
                                 "passwords and keys; false: the copy here is deleted")


class OffsiteRestoreBody(_Model):
    destination: str = Field(description="The destination holding the copy (a row's places.offsite of "
                                         "GET /api/v1/links/{name}/copies)")
    server: str = Field(description="The server of the backup on the machine of the link")
    role: str = Field("production", description="production or test")
    file: str = Field(description="The backup's file name")
    target: str = Field("", description="The link of the machine the new instance is made on; empty with dry_run: "
                                        "every other machine is asked, the first that can hold it chosen")
    workspace: str = Field("", description="The workspace of that machine (empty: the first that can hold it)")
    name: str = Field("", description="The new instance's name (empty: the backup's database's)")
    neutralize: bool = Field(True, description="Restored neutralized: outgoing mail and scheduled actions off")
    add_repositories: bool = Field(False, description="Add the OCA repositories that have its missing modules")
    allow_missing: bool = Field(False, description="Restore even with modules whose code is nowhere there")
    dry_run: bool = Field(True, description="true: the machines it may go to and the plan, nothing started; false: "
                                            "the job on target")


class IdentityFactorLinkBody(_Model):
    confirm: str = Field(description="The name of the link, typed")
    person: str = Field(description="The person served here (its name on this panel) whose second step is set up "
                                    "again with a new one-time link")


class PortalPublishBody(_Model):
    host: str = Field(description="The customers' portal's name (a host name whose DNS record points to this machine); "
                                  "empty: the portal and the staff's panel taken away")
    panel: Optional[str] = Field(None, description="The staff's panel's name, published with the portal's (one site, "
                                                   "one certificate); empty: none; not given: the one of now")


class PanelSecondFactorBody(_Model):
    user: str = Field(description="A user of this machine (not of the workspaces)")
    required: bool = Field(description="true: a second step at the staff panel (the default); false: a password alone")


class PortalPasskeysBody(_Model):
    domain: str = Field(description="The passkeys' domain (their RP ID): a domain the portal's and the staff's "
                                    "panel's names are under, as esempio.it; empty: each name its own")
    confirm: str = Field("", description="The domain typed again (or off), when passkeys made on the RP IDs of now "
                                         "would stop working: the answer of before says how many")


class AgentRelayBody(_Model):
    relay: str = Field(description="The link of this machine to the relay (a machine with a public address it "
                                   "reaches): this machine's SSH is published on a port of its loopback")


class LinkRelayBody(_Model):
    host: str = Field("", description="The relay's address (its sshd); empty: the link's SSH goes directly again")
    port: int = Field(22, description="The relay's SSH port")
    host_key: Optional[str] = Field(None, description="The relay's host key, \"<type> <base64>\"; without it the "
                                                      "answer gives it (saved: false), to be compared and sent back")
    tunnel_port: Optional[int] = Field(None, description="The port of the relay's loopback the machine's tunnel "
                                                         "listens on (31000-31999: the machine's page says it)")
    machine_host_key: Optional[str] = Field(None, description="The machine's own SSH host key, when it changes "
                                                              "(default: the link's, kept)")
    fetch_machine_key: bool = Field(False, description="true: read the machine's host key through the relay and "
                                                       "give it (saved: false), to be compared and sent back")


class HandoverPrepared(BaseModel):
    code: Optional[str] = Field(None, description="The handover code, given once and kept here as a hash only: for "
                                                  "the customer, sent as a password. null in an answer repeated for "
                                                  "an Idempotency-Key: Redo the code on the page for a new one")
    handover: Dict[str, Any] = Field(description="The handover as its page has it: its phase, expiry, instances")


class Reception(BaseModel):
    id: str = Field(description="The handover's id: follow the reception at /api/v1/handovers/{id}")
    offer: Optional[Dict[str, Any]] = Field(None, description="dry_run=true: what arrives (instances, people, "
                                                              "sizes), what this machine has and lacks, what does "
                                                              "not pass and why")
    job: Optional[JobRow] = Field(None, description="dry_run=false: the job of the reception")
    follow: Optional[str] = Field(None, description="dry_run=false: where to follow the job")
    log: Optional[str] = Field(None, description="dry_run=false: where to read its log from an offset")


def _schema(doc: dict, schema: dict) -> dict:
    """schema with its $ref (and an Optional's anyOf [ref, null]) followed."""
    for _ in range(5):
        if "$ref" in schema:
            schema = doc.get("components", {}).get("schemas", {}).get(schema["$ref"].rsplit("/", 1)[-1], {})
        elif "anyOf" in schema:
            schema = next((s for s in schema["anyOf"] if s.get("type") != "null"), {})
        elif schema.get("type") == "array" and "items" in schema:
            schema = schema["items"]
        else:
            break
    return schema


def _type(doc: dict, schema: dict) -> str:
    if "$ref" in schema:
        return schema["$ref"].rsplit("/", 1)[-1]
    if "anyOf" in schema:
        return " | ".join(_type(doc, s) for s in schema["anyOf"])
    if schema.get("type") == "array":
        return f"list of {_type(doc, schema.get('items') or {})}"
    return str(schema.get("type") or "object")


def _fields(doc: dict, schema: dict) -> list:
    found = _schema(doc, schema)
    required = set(found.get("required") or ())
    return [{"name": name, "type": _type(doc, value), "required": name in required,
             "description": value.get("description") or _schema(doc, value).get("description") or ""}
            for name, value in (found.get("properties") or {}).items()]


def reading(doc: dict) -> list:
    """The routes of the OpenAPI document as the docs page lists them."""
    rows = []
    for path, methods in doc.get("paths", {}).items():
        for method, op in methods.items():
            body = (((op.get("requestBody") or {}).get("content") or {}).get("application/json") or {}).get("schema")
            answers = []
            for code, answer in sorted((op.get("responses") or {}).items()):
                schema = ((answer.get("content") or {}).get("application/json") or {}).get("schema")
                answers.append({"code": code, "description": answer.get("description") or "",
                                "type": _type(doc, schema) if schema else "",
                                "fields": _fields(doc, schema) if schema and str(code).startswith("2") else []})
            rows.append({"method": method.upper(), "path": path, "summary": op.get("summary") or "",
                         "description": op.get("description") or "",
                         "parameters": [{"name": p["name"], "in": p["in"], "required": p.get("required", False),
                                         "type": _type(doc, p.get("schema") or {}),
                                         "description": p.get("description") or ""}
                                        for p in op.get("parameters") or []],
                         "body": _fields(doc, body) if body else [], "responses": answers})
    return rows
