# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Odoo in Docker Compose plugin: servers of type docker.

An instance is an Odoo 12 or later that runs in a compose project (restart
type compose, its service the project's folder), from a DockerOdooPLM stack
or the official odoo image alike. Everything it does goes through the
project's root helper (omniacli compose-helper, composehelper.py), which
refuses a project the caller could change:

- after a pull, click-odoo-update in a container of its own of the Odoo
  service, OmniaCLI's tools mounted (no image has to carry them); not on
  Odoo 12, whose Python (3.5) cannot run it: the job says so;
- the backup is odoo db dump, the zip named as the Odoo plugin names it;
  the restore odoo db load --force, neutralized or not, between a stop and
  a start, then the modules updated (Odoo 12 to 15 have no odoo db nor odoo
  neutralize: the helper runs odoo/legacy_db.py there, the same zip);
- the log is docker compose logs of the Odoo service; the database shell
  psql in the database service.

Copy production to test: a new backup of production (kept with its
backups), loaded into test's database neutralized (odoo db load: a new
database.uuid), the changed modules updated, test started; test's filestore
shared with production through hard links (the default: the backup without
filestore, then the helper's link-filestore; Odoo 19 and later), copied, or
none.

Not in it yet: setting every password to admin, discover, the CPU and
memory charts.

It imports from OmniaCLI only omniacli.plugin_api, as a plugin of its own
package does.
"""

from __future__ import annotations

import asyncio
import configparser
import datetime
import json
import re
import shlex
import zipfile
from dataclasses import dataclass
from pathlib import Path

import httpx

from ..plugin_api import (
    UPDATE_TOOLTIP,
    COMPOSE_TOOLS,
    ERROR,
    PLUGIN_API,
    WARNING,
    Action,
    ActionRefused,
    Check,
    ConfigError,
    Field,
    Instance,
    Job,
    JobFailed,
    Server,
    ServicePlugin,
    backup_before_update,
    backup_into,
    capture,
    catches_mail,
    compose_containers,
    instance_off,
    login_answer,
    neutralized_copy,
    pip_lines,
    restart,
    run,
    start,
    stop,
    vector_refusal,
)
from .. import dumpinfo, zerodowntime

# the oldest Odoo of this type: odoo db dump/load and odoo neutralize are in the command line from 16
# (cli/db.py, cli/neutralize.py, read in odoo:16.0 of 2025-09-09 and odoo:17.0 of 2026-09-08); 12 to 15
# have neither, the compose helper runs odoo/legacy_db.py there (odoo:12.0 to 15.0, 01/12/2026)
MIN_MAJOR = 12
# odoo db dump --no-filestore: from Odoo 19
NO_FILESTORE_MAJOR = 19
# the port Odoo listens on in its container
ODOO_PORT = 8069
# the name of a backup made without the filestore ends so (as the Odoo plugin's)
NO_FILESTORE = "_nofilestore"
DATABASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
MODULE = re.compile(r"[a-z0-9][a-z0-9_]{0,99}")
_VERSION = re.compile(r"(?:Odoo|OpenERP) Server (?:saas~)?(\d+)")
_SERIES = re.compile(r"(?:Odoo|OpenERP) Server (?:saas~)?(\d+)\.(\d+)")
# OpenERP 6.1 (templates/openerp-6.1): its odoo --version says OpenERP Server 6.1, read as 6; the helper runs
# db61 of its image for its dump, load and neutralization
OPENERP_MAJOR = 6
# the tags of the images built on the machine (stacktemplates.IMAGE_PREFIX): no registry has them
LOCAL_IMAGES = "omniacli-local/"
HELPER_TIMEOUT = 120
# the state of a service without a container, and the states of one that serves nothing (a load-only restore
# neutralized stops it for any other: running, restarting, paused, unknown)
ABSENT = "absent"
NOT_SERVING = ("exited", "created", ABSENT)
# what the database knows, asked while a dialog waits
MODULES_TIMEOUT = 15
# a dump or a load of a big database
DATA_TIMEOUT = 6 * 3600
# Copy production to test: what test's filestore becomes
COPY_FILESTORE = (("share", "shared with production (hard links, no extra disk space)"),
                  ("copy", "a copy of production's"),
                  ("none", "none (test without attachments)"))

# the db_service of an instance on the machine's cluster (machinedb.DB_SERVICE)
MACHINE_DB = "machine"
# and of one on a database of another machine (stacktemplates.REMOTE_DB_SERVICE)
REMOTE_DB = "remote"
# a backup loaded drops the database and makes it again: on the cluster of a linked OmniaCLI the
# instance's role makes no database (AD-002), so the database would be dropped and not made again
ON_LINKED_CLUSTER = ("{key} has its database on the cluster of a linked machine, where its role makes no database: "
                     "a backup is not loaded over it nor tried beside it from here. Restore it into a new instance")


def on_linked_cluster(instance: Instance) -> bool:
    """The instance's database is on the cluster of a linked OmniaCLI (its record, instance.json)."""
    if instance.options.db_service != REMOTE_DB:
        return False
    try:
        meta = json.loads((Path(instance.restart.service).parent / "instance.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(meta, dict) and bool(meta.get("database_link"))

MCP_HELP = """Servers of type docker: Odoo 12 or later in a Docker Compose project, driven
through OmniaCLI's root helper. update_test updates the changed modules
(click-odoo-update; not on Odoo 12, whose Python is 3.5: update them by name)
before the restart. A backup zip is odoo db dump's (Odoo 12-15: the same zip, made by
omniacli/odoo/legacy_db.py): the
database dump and the filestore, restored with odoo db load or Odoo's
database manager. The log is docker compose logs of the Odoo service."""


@dataclass
class DockerOptions:
    database: str
    odoo_service: str = "odoo"
    db_service: str = "db"
    http_port: int | None = None
    update_modules: bool = True


def _require(data: dict, key: str, where: str):
    value = data.get(key)
    if value in (None, ""):
        raise ConfigError(f"{where}: {key} is required")
    return value


def odoo_major(version: str) -> int | None:
    """From odoo --version: Odoo Server 20.0-20260926 -> 20."""
    found = _VERSION.search(version)
    return int(found.group(1)) if found else None


def _backup_problem(backup_zip: Path) -> str | None:
    """Why Odoo cannot load this file, told before the instance is stopped."""
    try:
        with zipfile.ZipFile(backup_zip) as zf:
            found = "dump.sql" in zf.namelist()
    except (OSError, zipfile.BadZipFile) as exc:
        return f"{backup_zip.name} is not a zip that can be read: {exc}"
    return None if found else f"{backup_zip.name} is not an Odoo backup: it has no dump.sql"


def backup_major(backup_zip: Path) -> int | None:
    """The major Odoo version of the database in a backup zip, from its
    manifest.json (odoo db dump and Odoo's database manager write one)."""
    try:
        with zipfile.ZipFile(backup_zip) as zf:
            manifest = json.loads(zf.read("manifest.json"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return None
    if not isinstance(manifest, dict):
        return None
    found = re.match(r"(?:saas~)?(\d+)", str(manifest.get("major_version") or manifest.get("version") or ""))
    return int(found.group(1)) if found else None


async def _helper(job: Job, instance: Instance, action: str, *args: str,
                  stdin: Path | None = None, stdout: Path | None = None,
                  timeout: float = DATA_TIMEOUT) -> None:
    """The helper's action with its output in the job log, or a file to
    the helper's input (stdin) or its output into a file (stdout): the zip
    of a load or of a dump. Its error output always goes to the job log."""
    cmd = instance.restart.command(action, *args)
    if stdin is None and stdout is None:
        await run(job, cmd, timeout=timeout)
        return
    job.log(f"$ {shlex.join(cmd)}" + (f" < {stdin}" if stdin else "") + (f" > {stdout}" if stdout else ""))
    with open(stdin, "rb") if stdin else open("/dev/null", "rb") as source, \
            open(stdout, "wb") if stdout else open("/dev/null", "wb") as dest:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=source, stdout=dest if stdout else asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE if stdout else asyncio.subprocess.STDOUT,
            start_new_session=True)
        stream = proc.stderr if stdout else proc.stdout

        async def follow():
            async for line in stream:
                job.log(line.decode(errors="replace").rstrip())

        try:
            await asyncio.wait_for(asyncio.gather(follow(), proc.wait()), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise JobFailed(f"{action} did not end within {timeout:.0f} s")
    if proc.returncode:
        raise JobFailed(f"{action} ended with exit code {proc.returncode}")


def backup_series(backup_zip: Path) -> str | None:
    """The series of the database in a backup zip, from its manifest.json (6.1, 19.0: dumpinfo.series_of)."""
    try:
        with zipfile.ZipFile(backup_zip) as zf:
            manifest = json.loads(zf.read("manifest.json"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return None
    if not isinstance(manifest, dict):
        return None
    return dumpinfo.series_of(manifest.get("major_version") or manifest.get("version"))


async def other_series(instance: Instance, backup_zip: Path, major: int | None, found: int | None) -> str | None:
    """Why a backup of OpenERP is not loaded into the instance (None: it may be): 6.0 and 6.1 are both major 6, and
    told apart by their series only, the instance's from its odoo --version (OpenERP Server 6.1-…). Asked only of
    an OpenERP (before 7.0): an Odoo's major is its series."""
    if major is None or found != major or major >= dumpinfo.SERIES_MINOR_BEFORE:
        return None
    code, out = await capture(instance.restart.command("version", instance.options.odoo_service),
                              timeout=HELPER_TIMEOUT)
    mine = _SERIES.search(out) if code == 0 else None
    ours = dumpinfo.series_of(f"{mine.group(1)}.{mine.group(2)}") if mine else None
    theirs = backup_series(backup_zip)
    if ours and theirs and ours != theirs:
        return (f"{backup_zip.name} is a database of Odoo {theirs}, {instance.key} runs Odoo {ours}: a database is "
                "not loaded into another version")
    return None


async def instance_major(instance: Instance) -> int | None:
    """The major Odoo version the instance's Odoo service runs (None: unknown)."""
    code, out = await capture(instance.restart.command("version", instance.options.odoo_service),
                              timeout=HELPER_TIMEOUT)
    return odoo_major(out) if code == 0 else None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _conf_value(path: Path, key: str) -> str | None:
    """A value of the [options] of an odoo.conf (None: not set there)."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path, encoding="utf-8")
    if not path.is_file():
        raise OSError(f"no {path}")
    return parser.get("options", key, fallback=None)


# the answer of odoo/verify_check.py
VERIFY_MARK = "OMNIACLI-VERIFY "
# Docker Hub: where a newer image of a tag is looked for (another registry: unknown)
HUB_AUTH = "https://auth.docker.io/token"
HUB = "https://registry-1.docker.io"
MANIFESTS = ", ".join(("application/vnd.oci.image.index.v1+json",
                       "application/vnd.docker.distribution.manifest.list.v2+json",
                       "application/vnd.docker.distribution.manifest.v2+json",
                       "application/vnd.oci.image.manifest.v1+json"))


async def registry_digest(image: str) -> str | None:
    """The digest Docker Hub publishes now for an image's tag (odoo:19.0,
    user/repo:tag); None for an image of another registry."""
    if image.startswith(LOCAL_IMAGES):
        return None
    name, _, tag = image.rpartition(":")
    if not name or "/" in tag:
        name, tag = image, "latest"
    first = name.split("/")[0]
    if "/" in name and ("." in first or ":" in first or first == "localhost"):
        return None
    repository = name if "/" in name else f"library/{name}"
    async with httpx.AsyncClient(timeout=20) as client:
        token = (await client.get(HUB_AUTH, params={"service": "registry.docker.io",
                                                    "scope": f"repository:{repository}:pull"})).json()["token"]
        resp = await client.head(f"{HUB}/v2/{repository}/manifests/{tag}",
                                 headers={"Authorization": f"Bearer {token}", "Accept": MANIFESTS})
        resp.raise_for_status()
        return resp.headers.get("docker-content-digest")


class DockerPlugin(ServicePlugin):
    name = "docker"
    label = "Odoo (Docker Compose)"
    api_version = PLUGIN_API
    mcp_help = MCP_HELP

    async def archive_files(self, job: Job, instance: Instance) -> list[tuple[str, bytes]]:
        """compose.yaml, config/odoo.conf, the role's omniacli.json and the
        instance's instance.json (a workspace's: its template), the packages
        pip installed in the container; not .env (root's: the database's
        password; a new instance makes its own)."""
        project = Path(instance.restart.service)
        found = []
        for name, path in (("compose.yaml", project / "compose.yaml"), ("odoo.conf", project / "config" / "odoo.conf"),
                           ("omniacli.json", project / "omniacli.json"), ("instance.json", project.parent / "instance.json")):
            try:
                found.append((name, path.read_bytes()))
            except OSError:
                job.log(f"{path}: not there, not in the archive")
        code, out = await capture(instance.restart.command("pip-freeze", instance.options.odoo_service),
                                  timeout=HELPER_TIMEOUT)
        if code == 0:
            found.append(("pip-freeze.txt", pip_lines(out)))
        else:
            job.log(f"WARNING: the Python packages of the container are not listed: {out[-200:]}")
        return found

    @property
    def has_verify(self) -> bool:
        return True

    async def verify_backup(self, job: Job, instance: Instance, backup_zip: Path) -> dict:
        """The helper's verify: the zip loaded into a database of its own, in
        a container of its own beside the instance's database, read by
        odoo/verify_check.py, dropped with its filestore."""
        if on_linked_cluster(instance):
            raise JobFailed(ON_LINKED_CLUSTER.format(key=instance.key))
        major, found = await instance_major(instance), backup_major(backup_zip)
        if major is not None and found is not None and found != major:
            raise JobFailed(f"{backup_zip.name} is a database of Odoo {found}, {instance.key} runs Odoo {major}: "
                            "its image cannot load it")
        refused = await other_series(instance, backup_zip, major, found)
        if refused:
            raise JobFailed(refused)
        before = len(job.lines)
        job.log(f"--- restore {backup_zip.name} for a try, into a database of its own (dropped after)")
        await _helper(job, instance, "verify", instance.options.odoo_service, stdin=backup_zip)
        for line in reversed(job.lines[before:]):
            mark = line.find(VERIFY_MARK)
            if mark >= 0:
                try:
                    return json.loads(line[mark + len(VERIFY_MARK):])
                except ValueError:
                    break
        raise JobFailed("the restore ended, but its database could not be read (no answer of verify_check.py)")

    async def summary(self, instance: Instance) -> dict:
        """The Odoo of its image (its build date), the workers of its
        odoo.conf, and whether the registry has a newer image of its tag."""
        opts, project = instance.options, Path(instance.restart.service)
        found: dict = {}
        code, out = await capture(instance.restart.command("version", opts.odoo_service), timeout=HELPER_TIMEOUT)
        if code == 0 and out.strip():
            found["version"] = out.strip().splitlines()[-1].removeprefix("Odoo Server ").strip()
        try:
            workers = _conf_value(project / "config" / "odoo.conf", "workers")
            found["workers"] = int(workers) if workers is not None else 0
        except (OSError, ValueError):
            pass
        code, out = await capture(instance.restart.command("image", opts.odoo_service), timeout=HELPER_TIMEOUT)
        try:
            state = json.loads(out.strip().splitlines()[-1]) if code == 0 and out.strip() else None
        except ValueError:
            state = None
        if state and state.get("image"):
            image = {"name": state["image"], "update": None, "error": None}
            try:
                published = await registry_digest(state["image"])
                if published:
                    image["update"] = not any(d.endswith("@" + published) for d in state.get("digests") or [])
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                image["error"] = f"the registry cannot be reached: {type(exc).__name__}"
            found["image"] = image
        # what the panel does not do for this Odoo, with why (OpenERP 6.1's template): the page, REST and MCP
        if instance_off(instance):
            found["off"] = instance_off(instance)
        return found

    def shell_paths(self, instance: Instance) -> list[dict]:
        """Its compose project; in it, the commands of its containers."""
        opts, project = instance.options, Path(instance.restart.service)
        cd = f"cd {shlex.quote(str(project))} && docker compose "
        db = shlex.quote(opts.database)
        rows = [{"label": "Compose project", "value": str(project), "kind": "path"}]
        for label, path in (("Addons", project / "addons"), ("Config file", project / "config" / "odoo.conf")):
            if path.exists():
                rows.append({"label": label, "value": str(path), "kind": "path"})
        return rows + [
            {"label": "Log", "value": f"{cd}logs -f --tail 200 {opts.odoo_service}", "kind": "command"},
            {"label": "Odoo shell", "value": f"{cd}exec {opts.odoo_service} odoo shell -d {db} --no-http",
             "kind": "command"},
            {"label": "Update all modules", "value": f"{cd}run --rm {opts.odoo_service} odoo -d {db} -u all "
                                                     "--stop-after-init --no-http", "kind": "command"},
            {"label": "Install Python packages", "value": f"{cd}exec {opts.odoo_service} python3 -m pip install "
                                                          "--user --break-system-packages ...", "kind": "command"},
            # on the machine's cluster: from the Odoo service, as its own role
            {"label": "psql", "value": f"{cd}exec {opts.odoo_service} psql {db}" if opts.db_service in (MACHINE_DB, REMOTE_DB)
             else f"{cd}exec {opts.db_service} sh -c 'exec psql -U \"$POSTGRES_USER\" {db}'", "kind": "command"},
            {"label": "Bash in the container", "value": f"{cd}exec {opts.odoo_service} bash", "kind": "command"},
        ]

    @property
    def has_compose(self) -> bool:
        return True

    def parse_options(self, data: dict, where: str, restart_type: str) -> DockerOptions:
        if restart_type != "compose":
            raise ConfigError(f"{where}.restart: {self.label} runs in Docker Compose: restart type compose")
        database = str(_require(data, "database", where))
        if not DATABASE.fullmatch(database):
            raise ConfigError(f"{where}.database: {database!r} is not a database name")
        services = {}
        for key, default in (("odoo_service", "odoo"), ("db_service", "db")):
            services[key] = str(data.get(key) or default)
            if not SERVICE.fullmatch(services[key]):
                raise ConfigError(f"{where}.{key}: {services[key]!r} is not a compose service name")
        http_port = data.get("http_port")
        if http_port in (None, "", 0):
            http_port = None
        elif isinstance(http_port, bool) or not str(http_port).isdigit() or not 1 <= int(http_port) <= 65535:
            raise ConfigError(f"{where}.http_port: {http_port!r} is not a port (1-65535)")
        else:
            http_port = int(http_port)
        return DockerOptions(database=database, http_port=http_port,
                             update_modules=bool(data.get("update_modules", True)), **services)

    def options_to_dict(self, options: DockerOptions) -> dict:
        data = {"database": options.database, "odoo_service": options.odoo_service,
                "db_service": options.db_service, "update_modules": options.update_modules}
        if options.http_port is not None:
            data["http_port"] = options.http_port
        return data

    # --- checks ----------------------------------------------------------

    async def checks(self, instance: Instance) -> list[Check]:
        target = instance.key
        opts = instance.options
        found = []
        code, out = await capture(instance.restart.command("version", opts.odoo_service), timeout=HELPER_TIMEOUT)
        major = odoo_major(out) if code == 0 else None
        if code:
            found.append(Check(target, "Odoo", False, f"odoo --version in {opts.odoo_service}: "
                               f"{out.splitlines()[-1] if out else code}"))
        elif major is None or (major < MIN_MAJOR and major != OPENERP_MAJOR):
            found.append(Check(target, "Odoo", False, f"{out.strip()}: {self.label} needs Odoo {MIN_MAJOR} or later"))
        else:
            found.append(Check(target, "Odoo", True, out.strip()))
        if opts.http_port is not None:
            code, out = await capture(instance.restart.command("port", opts.odoo_service, str(ODOO_PORT)),
                                      timeout=HELPER_TIMEOUT)
            published = out.strip().rsplit(":", 1)[-1] if code == 0 else ""
            found.append(Check(target, "HTTP port", published == str(opts.http_port),
                               f"{opts.odoo_service}:{ODOO_PORT} is published on {out.strip()}"
                               if code == 0 else f"{opts.odoo_service}:{ODOO_PORT} is not published: {out.strip()}"))
        tool = COMPOSE_TOOLS / "bin" / "click-odoo-update"
        found.append(Check(target, "Tools", tool.is_file(),
                           f"{tool} is there" if tool.is_file() else
                           f"{tool} is missing: the update of the changed modules fails (the package installs it)",
                           ERROR if opts.update_modules else WARNING))
        code, out = await capture(instance.restart.command("state"), timeout=HELPER_TIMEOUT)
        if code == 0:
            present = set()
            for line in out.splitlines():
                try:
                    present.add(json.loads(line).get("Service"))
                except (ValueError, AttributeError):
                    continue  # a warning of docker compose
            # on the machine's cluster the database is no service of the project
            wanted = (opts.odoo_service,) if opts.db_service in (MACHINE_DB, REMOTE_DB) else (opts.odoo_service, opts.db_service)
            missing = [s for s in wanted if s not in present]
            found.append(Check(target, "Services", not missing,
                               (f"{opts.odoo_service} and {opts.db_service} are services of the project"
                                if len(wanted) > 1 else f"{opts.odoo_service} is a service of the project") if not missing
                               else f"no container of {', '.join(missing)} in the project (never started, "
                                    "or not one of its services)"))
        return found

    # --- what follows a pull, backup, restore ------------------------------

    async def after_pull(self, job: Job, instance: Instance) -> None:
        await self.pip_requirements(job, instance)
        await self._update_changed(job, instance)

    async def stop_serving(self, job: Job, instance: Instance) -> bool:
        """The Odoo service stopped before an update moves the repositories
        its container mounts (./addons), the database kept for the update of
        the modules: a running Odoo would serve the old Python with the new
        views, templates and static files, and import new code, until its
        restart."""
        if instance.restart.type != "compose":
            return False
        service = instance.options.odoo_service
        # an instance of a workspace: its users get the maintenance page meanwhile, not nginx's 502
        target = zerodowntime.site(instance)
        if target is not None:
            await zerodowntime.maintenance(job, target, True)
        job.log(f"--- {service} stopped while its code moves and its modules are updated: its users wait until it "
                "starts again (the update without stopping keeps it serving)")
        try:
            await _helper(job, instance, "stop-service", service, timeout=HELPER_TIMEOUT)
        except BaseException:
            if target is not None:
                await zerodowntime.maintenance(job, target, False)
            raise
        return True

    async def start_serving(self, job: Job, instance: Instance, wait: bool = True) -> None:
        """The maintenance page taken away once the Odoo service answers
        /web/login (at most zerodowntime.HEALTH_TIMEOUT), or at once: until
        then nginx gives it for Odoo's 502 while it starts."""
        target = zerodowntime.site(instance)
        if target is None:
            return
        port = instance.options.http_port
        if wait and port and not await zerodowntime.answers(port):
            job.warn(f"{instance.options.odoo_service} did not answer /web/login within "
                     f"{zerodowntime.HEALTH_TIMEOUT} s: the maintenance page is taken away all the same")
        await zerodowntime.maintenance(job, target, False)

    async def pip_requirements(self, job: Job, instance: Instance, only: str | None = None) -> None:
        """The requirements.txt of each repository of addons (or of the one
        named), installed for the Odoo service in a container of its own
        (compose-helper pip-requirements: the service may be stopped for
        the update), on the volume its Odoo reads: before its modules are
        updated or installed."""
        for repo in instance.repositories:
            if only is None or repo.name == only:
                job.log(f"--- Python packages of {repo.name}")
                await _helper(job, instance, "pip-requirements", instance.options.odoo_service, repo.name)

    async def install_modules(self, job: Job, instance: Instance, modules: list[str]) -> None:
        """odoo -i <modules> --stop-after-init into the instance's existing
        database, in a container of the Odoo service of its own (compose-helper
        update --install: the service running, or stopped by an update first),
        a neutralized database's crons kept off: Add modules. odoo -i updates
        the list of the modules first, as Apps › Update Apps List."""
        if instance_off(instance).get("modules"):
            raise JobFailed(instance_off(instance)["modules"])
        bad = [m for m in modules if not MODULE.fullmatch(m)]
        if not modules or bad:
            raise JobFailed(f"invalid module list: {', '.join(bad) or 'empty'}")
        opts = instance.options
        job.log(f"--- install {', '.join(modules)} in database {opts.database}")
        await _helper(job, instance, "update", opts.odoo_service, opts.database, "--install", ",".join(modules))

    async def update_named_modules(self, job: Job, instance: Instance, modules: list[str]) -> None:
        """odoo -u <modules> --stop-after-init (compose-helper update
        --modules), a neutralized database's crons kept off: a module
        uploaded again as a .zip, installed already."""
        if instance_off(instance).get("modules"):
            raise JobFailed(instance_off(instance)["modules"])
        bad = [m for m in modules if not MODULE.fullmatch(m)]
        if not modules or bad:
            raise JobFailed(f"invalid module list: {', '.join(bad) or 'empty'}")
        opts = instance.options
        job.log(f"--- update {', '.join(modules)} in database {opts.database}")
        await _helper(job, instance, "update", opts.odoo_service, opts.database, "--modules", ",".join(modules))

    async def update_module_list(self, job: Job, instance: Instance) -> None:
        """Apps › Update the module list in the instance's database, in its
        running service (compose-helper update-list): the modules of its
        addons path, a module uploaded as a .zip too, shown in Apps."""
        opts = instance.options
        job.log(f"--- the list of the modules of database {opts.database} updated")
        await _helper(job, instance, "update-list", opts.odoo_service, opts.database)

    async def known_modules(self, instance: Instance) -> dict[str, str]:
        """{module: state} of what the instance's database knows
        (ir_module_module, compose-helper modules); JobFailed when it does
        not answer."""
        opts = instance.options
        code, out = await capture(instance.restart.command("modules", opts.db_service, opts.database),
                                  timeout=MODULES_TIMEOUT)
        if code:
            lines = [line for line in out.splitlines() if line.strip()]
            raise JobFailed(f"the database {opts.database} did not answer: {(lines[-1] if lines else code)}")
        found = {}
        for line in out.splitlines():
            name, sep, state = line.strip().partition("|")
            if sep and MODULE.fullmatch(name):
                found[name] = state
        return found

    async def module_infos(self, instance: Instance) -> list[dict]:
        """What the instance's database knows of each module (compose-helper
        modules-info: name, state, shortdesc, summary, author, license,
        depends): Add modules shows them and resolves their dependencies;
        JobFailed when it does not answer."""
        opts = instance.options
        code, out = await capture(instance.restart.command("modules-info", opts.db_service, opts.database),
                                  timeout=MODULES_TIMEOUT)
        if code:
            lines = [line for line in out.splitlines() if line.strip()]
            raise JobFailed(f"the database {opts.database} did not answer: {(lines[-1] if lines else code)}")
        found = []
        for line in out.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue  # a warning of docker compose
            if isinstance(row, dict) and MODULE.fullmatch(str(row.get("name") or "")):
                found.append(row)
        return found

    async def _update_changed(self, job: Job, instance: Instance, force: bool = False) -> None:
        if instance_off(instance).get("update"):
            job.log(f"WARNING: {instance_off(instance)['update']}")
            return
        if not instance.options.update_modules and not force:
            job.log("Module update disabled for this instance")
            return
        job.log("--- update changed modules")
        await _helper(job, instance, "update", instance.options.odoo_service, instance.options.database)

    async def backup(self, job: Job, instance: Instance, dest_dir: Path, options: dict | None = None) -> Path:
        filestore = not (options or {}).get("no_filestore")
        opts = instance.options
        if not filestore:
            major = await instance_major(instance)
            if major is not None and major < NO_FILESTORE_MAJOR:
                raise JobFailed(f"Odoo {major} cannot dump a database without its filestore "
                                f"(from Odoo {NO_FILESTORE_MAJOR}): make a backup with the filestore")
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = dest_dir / f"{opts.database}_{stamp}{'' if filestore else NO_FILESTORE}.zip"
        job.log(f"--- backup database {opts.database}" + ("" if filestore else " without its filestore")
                + f" to {dest}")
        partial = dest.with_suffix(".zip.part")
        try:
            await _helper(job, instance, "dump", opts.odoo_service, opts.database,
                          *([] if filestore else ["--no-filestore"]), stdout=partial)
            if not zipfile.is_zipfile(partial):
                raise JobFailed(f"the dump of {opts.database} is not a zip")
            partial.rename(dest)
        finally:
            partial.unlink(missing_ok=True)
        return dest

    async def backup_estimate(self, instance: Instance) -> dict:
        """The database's size from its own PostgreSQL (pg-report) and the
        files from the environment's newest backup, when there is one: the
        filestore lives in the project's data, which this user cannot read.
        None of the backup's lists (a compose dump takes the whole database)."""
        from .. import pgreport
        try:
            database = int((await pgreport.report(instance)).get("size") or 0)
        except JobFailed as exc:
            raise JobFailed(f"the size of the database cannot be read: {exc}") from exc
        files = None
        if self._host is not None:
            folder = self._host.backup_folder(instance)
            zips = sorted(folder.glob("*.zip"), key=lambda p: p.stat().st_mtime) if folder.is_dir() else []
            full = [z for z in zips if NO_FILESTORE not in z.stem]
            # the newest backup with the filestore holds it and a dump of the
            # database: what is beyond the database is the files, about
            if full:
                files = max(full[-1].stat().st_size - database, 0)
        return {"database": database, "files": files}

    def backup_fields(self) -> list[Field]:
        return [Field("no_filestore", "Without filestore", kind="checkbox", default=False,
                      help=f"Database only, no attachments: a smaller backup (Odoo {NO_FILESTORE_MAJOR} and "
                           "later). Restored, the instance has no attachments")]

    def restore_fields(self) -> list[Field]:
        return [Field("neutralize", "Neutralize: no scheduled actions, no outgoing mail", kind="checkbox",
                      default=True),
                Field("load_only", "Only load the database: not stopped (stopped during the load when "
                      "neutralized), no module update, no restart (development)", kind="checkbox", default=False)]

    def backup_problem(self, backup_zip: Path) -> str | None:
        return _backup_problem(backup_zip)

    async def restore(self, job: Job, instance: Instance, backup_zip: Path, options: dict) -> None:
        """Stop the instance, load the backup into its database (dropped
        first), update the changed modules, start it. Refused, before
        anything is touched, for a backup of another Odoo version."""
        opts = instance.options
        if on_linked_cluster(instance):
            raise JobFailed(ON_LINKED_CLUSTER.format(key=instance.key))
        neutralize = bool(options.get("neutralize", True))
        load_only = bool(options.get("load_only", False))
        major = await instance_major(instance)
        found = backup_major(backup_zip)
        if found is None:
            job.log(f"WARNING: {backup_zip.name} names no Odoo version (no manifest.json): not compared "
                    "with the instance's")
        elif major is not None and found != major:
            raise JobFailed(f"{backup_zip.name} is a database of Odoo {found}, {instance.key} runs Odoo "
                            f"{major}: a database is not loaded into another version")
        refused = await other_series(instance, backup_zip, major, found)
        if refused:
            raise JobFailed(refused)
        # a dump with the tables of Odoo Enterprise's ai module into a PostgreSQL without vector: refused before
        # anything is touched (Odoo's restore would lose them and say it succeeded)
        refused = vector_refusal(instance, backup_zip)
        if refused:
            raise JobFailed(refused)
        if catches_mail(instance) and not neutralize:
            # its mail is read in the Mail tab: a production's database would send it, or try to
            neutralize = True
            job.log(f"--- {instance.key} is a staging whose mail is caught: the database is neutralized "
                    "even though it was not asked")
        elif neutralized_copy(instance) and not neutralize:
            # a copy stays one (UX-019): a database restored into it not neutralized would be a production's
            neutralize = True
            job.log(f"--- {instance.key} is a neutralized copy: the database is neutralized even though it was "
                    "not asked")
        if not neutralize:
            job.log("WARNING: not neutralized: the copy keeps the scheduled actions and outgoing mail "
                    "servers of the backup")
        # a neutralized load is the dump loaded, then neutralized: a running Odoo would serve (and run the crons
        # of) the copy in between; also when only the database is loaded, its Odoo service alone is stopped for
        # it, and started again after, when it ran
        service = opts.odoo_service
        state = await self._service_state(instance, service) if load_only and neutralize else ABSENT
        # closed when it cannot tell (None): stopped all the same; a crash loop (restarting) too
        paused = state not in NOT_SERVING
        started_again = state in ("running", "restarting")
        if paused:
            if started_again:
                job.log(f"--- only the database is loaded: {instance.key} is not updated or restarted; {service} "
                        "stopped during the load when neutralized, started again after")
            elif state is None:
                job.log(f"--- only the database is loaded: {instance.key} is not updated or restarted; its state "
                        f"could not be read: {service} stopped during the load when neutralized, not started again "
                        "after (start it if it ran)")
            else:
                job.log(f"--- only the database is loaded: {instance.key} is not updated or restarted; {service} "
                        f"({state}) stopped during the load when neutralized, not started again after")
            await _helper(job, instance, "stop-service", service, timeout=HELPER_TIMEOUT)
        elif load_only:
            job.log(f"--- only the database is loaded: {instance.key} is not stopped, updated or restarted")
        else:
            await stop(job, instance)
        job.log(f"--- restore {backup_zip.name} into database {opts.database}"
                + (" (neutralized)" if neutralize else ""))
        try:
            # in a container of its own, which starts the database it needs
            await _helper(job, instance, "load", opts.odoo_service, opts.database,
                          *(["--neutralize"] if neutralize else []), stdin=backup_zip)
            if not load_only:
                await self._update_changed(job, instance, force=True)
        except JobFailed:
            if paused:
                job.log(f"{instance.key}: {service} is left stopped: its database may be missing or half restored")
            else:
                job.log(f"{instance.key}" + ("" if load_only else " is left stopped")
                        + ": its database may be missing or half restored")
            raise
        if paused and started_again:
            try:
                await _helper(job, instance, "start-service", service, timeout=HELPER_TIMEOUT)
            except JobFailed as exc:
                raise JobFailed(f"{instance.key}: the database is restored and neutralized, but {service} did not "
                                f"start again: start it ({exc})") from None
        if load_only:
            job.log(f"WARNING: the modules of {instance.key} are not updated and it is not restarted (its Odoo "
                    "stopped during the load when neutralized): do it by hand when the code differs from the backup's")
            return
        await start(job, instance)

    async def _service_state(self, instance: Instance, service: str) -> str | None:
        """The State docker gives the container of the project's service (running, restarting, exited...;
        ABSENT when it has none), read by compose-helper state as ops.compose_containers reads it (both formats
        of docker compose); None when it cannot be read."""
        code, out = await capture(instance.restart.command("state"), timeout=HELPER_TIMEOUT)
        containers = None if code else compose_containers(out)
        if containers is None:
            return None
        states = [str(c.get("State") or "") for c in containers if c.get("Service") == service]
        if not states:
            return ABSENT
        # more than one container of it (scaled): the one that serves most
        return next((s for s in ("running", "restarting") if s in states), states[0])

    # --- the pages ---------------------------------------------------------

    def log_service(self, instance: Instance) -> str | None:
        return instance.options.odoo_service

    def web_port(self, instance: Instance) -> int | None:
        return instance.options.http_port

    def tunnel_address(self, instance: Instance, path: str) -> tuple[str, int] | None:
        port = self.web_port(instance)
        return ("127.0.0.1", port) if port else None

    def search_text(self, instance: Instance) -> list[str]:
        return [instance.options.database, instance.restart.service]

    def describe(self, instance: Instance) -> dict:
        return {"database": instance.options.database, "project": instance.restart.service}

    def db_shell(self, instance: Instance) -> tuple[str, dict] | None:
        opts = instance.options
        return shlex.join(instance.restart.command("psql", opts.db_service, opts.database)), {}

    def container_shell(self, instance: Instance) -> str:
        """The Terminal console: a shell in the running Odoo container, as its
        user (odoo), through the helper."""
        return shlex.join(instance.restart.command("terminal", instance.options.odoo_service))

    def db_shell_as_service(self, instance: Instance) -> bool:
        # through the helper, as postgres in the database's container
        return False

    async def login_session(self, instance: Instance, request: str) -> dict:
        if instance_off(instance).get("login_as"):
            return {"error": instance_off(instance)["login_as"]}
        # odoo shell in the running Odoo service, through the helper
        opts = instance.options
        code, out = await capture(instance.restart.command("login", opts.odoo_service, opts.database, request),
                                  timeout=HELPER_TIMEOUT)
        return login_answer(code, out)

    def fields(self) -> list[Field]:
        return [
            Field("database", "Database", required=True),
            Field("odoo_service", "Odoo service", default="odoo", placeholder="odoo",
                  help="The service of the compose project that runs Odoo: its log, its backups, its updates"),
            Field("db_service", "Database service", default="db", placeholder="db",
                  help="The PostgreSQL service of the compose project: the database shell"),
            Field("http_port", "HTTP port", "number", placeholder="the port the machine publishes Odoo on",
                  help=f"Where this machine publishes the Odoo service's port {ODOO_PORT}: the link of the "
                       "instance and its tunnel; the HTTP port check compares it with docker's"),
            Field("update_modules", "Update changed modules", "checkbox", default=True),
        ]

    _host = None

    def router(self, host):
        # no routes: the host gives the folder of production's backups
        self._host = host
        return None

    def actions(self) -> list[Action]:
        return [
            Action("copy-production", "Copy production to test", self._copy_production, scope="server",
                   icon="backup",
                   params=(Field("filestore", "Filestore of test", "select", default="share",
                                 choices=COPY_FILESTORE,
                                 help="Shared: production and test on the same filesystem, Odoo "
                                      f"{NO_FILESTORE_MAJOR} and later"),),
                   prepare=_copy_params,
                   available=lambda srv: srv.production is not None and srv.test is not None,
                   tooltip="A new backup of production loaded into the test database, neutralized, "
                           "then the changed modules updated and test started",
                   confirm=lambda srv: f"Replace the database and the filestore of {srv.name} test with "
                                       "a copy of production's?",
                   title=lambda srv, params: f"Copy production to test {srv.name} "
                                             f"(filestore: {params['filestore']})"),
            Action("update", "Update modules", self._update, group="git", icon="github",
                   params=(Field("modules", "Modules, comma separated",
                                 placeholder="empty: the changed ones (click-odoo-update)"),
                           Field("restart", "Restart after the update", "checkbox", default=False)),
                   prepare=_update_params, title=_update_title,
                   tooltip=UPDATE_TOOLTIP),
            Action("pull-image", "Pull image", self._pull_image, group="service", icon="download",
                   tooltip="docker compose pull, then up -d: the containers made again with the newer images",
                   # the instance, not its project folder: a customer reads no folder of the machine
                   confirm=lambda inst: f"Pull the newer images of {inst.key} and make its "
                                        "containers again?",
                   title=lambda inst, params: f"Pull image {inst.key}"),
        ]

    async def _backup_before(self, job: Job, instance: Instance) -> None:
        if self._host is not None:
            await backup_before_update(job, instance, self._host.backup_folder(instance))

    async def _update(self, job: Job, instance: Instance, params: dict) -> None:
        await self._backup_before(job, instance)
        opts = instance.options
        if params["modules"]:
            job.log(f"--- update {', '.join(params['modules'])}")
            await _helper(job, instance, "update", opts.odoo_service, opts.database,
                          "--modules", ",".join(params["modules"]))
        else:
            await self._update_changed(job, instance, force=True)
        if params["restart"]:
            await restart(job, instance)

    async def _copy_production(self, job: Job, server: Server, params: dict) -> None:
        """Back up production, stop test, load the backup into its database
        neutralized, share or not production's filestore, update the
        changed modules, start test."""
        prod, test = server.production, server.test
        mode = params["filestore"]
        if self._host is None:
            raise JobFailed("the plugin was given no host: no folder for production's backup")
        major = await instance_major(prod)
        if major is None:
            raise JobFailed(f"the Odoo version of {prod.key} is not known: is it running?")
        test_major = await instance_major(test)
        if test_major is not None and test_major != major:
            raise JobFailed(f"production runs Odoo {major}, test Odoo {test_major}: "
                            "a database is not loaded into another version")
        if mode != "copy" and major < NO_FILESTORE_MAJOR:
            raise JobFailed(f"Odoo {major} cannot back up a database without its filestore "
                            f"(from Odoo {NO_FILESTORE_MAJOR}): copy the filestore")
        folder = self._host.backup_folder(prod)
        # the core's backup: a private folder and zip
        backup_zip = await backup_into(job, prod, folder, {"no_filestore": mode != "copy"})
        await stop(job, test)
        opts = test.options
        job.log(f"--- load {backup_zip.name} into database {opts.database} of test (neutralized)")
        try:
            await _helper(job, test, "load", opts.odoo_service, opts.database, "--neutralize", stdin=backup_zip)
            if mode == "share":
                job.log(f"--- the filestore of test: hard links to production's ({prod.options.database})")
                await _helper(job, test, "link-filestore", opts.odoo_service, opts.database,
                              prod.restart.service, prod.options.database)
            await self._update_changed(job, test, force=True)
        except JobFailed:
            job.log(f"{test.key} is left stopped: its database may be missing or half loaded")
            raise
        await start(job, test)

    async def _pull_image(self, job: Job, instance: Instance, params: dict) -> None:
        if "${BUILT_IMAGE}" in _read(Path(instance.restart.service) / "compose.yaml"):
            raise JobFailed("its image is built on this machine from its template, no registry has it: a new "
                            "version of the template builds the next one")
        await self._backup_before(job, instance)
        job.log(f"--- pull the images of {instance.restart.service}")
        await _helper(job, instance, "pull")
        # a newer image may have another Python: the repositories' packages again,
        # for it (pip installs only what is missing)
        await self.pip_requirements(job, instance)


def _copy_params(server: Server, params: dict) -> dict:
    mode = str(params.get("filestore") or "share")
    if mode not in dict(COPY_FILESTORE):
        raise ActionRefused(f"The filestore of test is one of {', '.join(dict(COPY_FILESTORE))}")
    for inst in (server.production, server.test):
        if inst is None or inst.restart.type != "compose":
            raise ActionRefused(f"{server.name}: production and test must both be compose projects")
    return {"filestore": mode}


def _update_params(instance: Instance, params: dict) -> dict:
    """The modules named (empty: the changed ones) and whether to restart."""
    raw = params.get("modules") or ""
    modules = [m.strip() for m in (raw if isinstance(raw, list) else str(raw).split(",")) if str(m).strip()]
    bad = [m for m in modules if not MODULE.fullmatch(m)]
    if bad:
        raise ActionRefused(f"Invalid modules: {', '.join(bad)}")
    return {"modules": modules, "restart": params.get("restart") in (True, "on", "true", "1", 1)}


def _update_title(instance: Instance, params: dict) -> str:
    what = ", ".join(params["modules"]) if params["modules"] else "changed modules"
    return f"Update {what} on {instance.key}" + (" + restart" if params["restart"] else "")
