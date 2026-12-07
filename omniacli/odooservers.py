# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A new Odoo server made by OmniaCLI, live at the end (docs/odoo_servers.md):
production, and a test made the same way when asked, each in
/opt/omniacli/servers/<server>/<prod|test>/ with its repositories, venv,
odoo.conf, database and systemd unit; Odoo runs as the user odoo.

What needs root (the folders, the venv made as odoo, the unit, the sudoers
lines) the root helper does (odoohelper.py, through sudo); the rest runs as
OmniaCLI's user (git) or as odoo through the sudoers lines the helper wrote
(pip, the database).
"""

from __future__ import annotations

import asyncio
import configparser
import re
import secrets
import shutil
import socket
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import odoohelper, ops
from .config import OMNIACLI_COMMAND, SERVER_NAME
from .jobs import Job, JobFailed
from .ops import as_user, capture, run

# the Odoo versions a server is made of, and the Pythons each runs on, read
# in Odoo's sources: 19.0 and 20.0 odoo/release.py MIN/MAX_PY_VERSION; 18.0
# setup.py python_requires >=3.10, its requirements.txt up to 3.14
PYTHONS = {"18.0": ((3, 10), (3, 14)), "19.0": ((3, 10), (3, 14)), "20.0": ((3, 12), (3, 14))}
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# https only, no user or token in it: those are the server's git credentials
REPOSITORY_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::\d{1,5})?/[A-Za-z0-9._~/-]+")
BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
DATABASE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}")
# the test a wizard makes beside its production: a server of its own (docs/environments.md)
TEST_SUFFIX = "-test"
# the first http port tried, then each 10 more; the gevent (websocket) port is 3 more
FIRST_PORT = 8069
PORT_STEP = 10
GEVENT_OFFSET = 3
CLONE_TIMEOUT = 3600
DATABASE_TIMEOUT = 1800
HELPER_TIMEOUT = 600
UP_TIMEOUT = 120
PIP_TIMEOUT = 1800
# the scripts OmniaCLI runs in an Odoo venv (click-odoo-update, -backupdb)
CLI_PACKAGE = "click-odoo-contrib"
WORKERS = {"production": 2, "test": 0}
HINT = ("sudo does not allow the Odoo servers' helper to OmniaCLI's user: as root, set OMNIACLI_ODOO_SERVERS=1 "
        "in /etc/default/omniacli and run dpkg-reconfigure omniacli")
# the Debian packages pip needs to build Odoo's requirements (psycopg2,
# python-ldap) and the venv; checked before anything is made
PACKAGES = ("git", "python3-venv", "python3-dev", "build-essential", "libpq-dev", "libldap2-dev", "libsasl2-dev")


@dataclass
class RepoSpec:
    name: str
    url: str
    branches: dict[str, str]


@dataclass
class ServerSpec:
    name: str
    version: str
    test: bool
    repositories: list[RepoSpec]
    databases: dict[str, str]
    python: str = ""
    ports: dict[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def roles(self) -> list[str]:
        return ["production", "test"] if self.test else ["production"]

    def server_of(self, role: str) -> str:
        """The server of a role: the production is the server named in the
        wizard, the test its test server <name>-test (docs/environments.md)."""
        return self.name if role == "production" else f"{self.name}{TEST_SUFFIX}"


def folder(server: str, role: str) -> Path:
    return odoohelper.role_folder(server, role)


def instance_folder(inst) -> Path:
    """The folder of an instance made here: its odoo.conf's (a test server
    split from its production keeps the folder made for both, <name>/test)."""
    return inst.options.odoo_config.parent


def managed(server) -> bool:
    """A server this module made: each Odoo config is <base>/<server>/<prod|test>/odoo.conf."""
    if not server.instances:
        return False
    for inst in server.instances.values():
        conf = getattr(inst.options, "odoo_config", None)
        if conf is None or conf.name != "odoo.conf" or conf.parent.parent.parent != odoohelper.BASE \
                or conf.parent.name not in odoohelper.ROLES.values():
            return False
    return True


def check_repository(name: str, url: str, branch: str) -> None:
    if not REPOSITORY_NAME.fullmatch(name):
        raise JobFailed(f"{name!r} is not a repository name (a-z A-Z 0-9 . _ -)")
    if not REPOSITORY_URL.fullmatch(url) or ".." in url:
        raise JobFailed(f"{url!r} is not an https:// address of a repository (no user or token in it: "
                        "those are the server's git credentials)")
    if not BRANCH.fullmatch(branch) or branch.startswith(("-", "/")) or ".." in branch:
        raise JobFailed(f"{branch!r} is not a branch name")


def parse_spec(payload: dict, taken: set[str]) -> ServerSpec:
    """The wizard's request, checked; JobFailed says what is wrong."""
    name = str(payload.get("name") or "").strip()
    if not SERVER_NAME.fullmatch(name) or len(name) > odoohelper.MAX_NAME or ".." in name:
        raise JobFailed(f"{name!r} is not a server name (letters, digits . _ -, 64 at most)")
    if name in taken:
        raise JobFailed(f"a server {name} exists already")
    if payload.get("test") and f"{name}{TEST_SUFFIX}" in taken:
        raise JobFailed(f"a server {name}{TEST_SUFFIX} exists already: it would be the test of {name}")
    version = str(payload.get("version") or "")
    if version not in PYTHONS:
        raise JobFailed(f"Odoo {version!r}: one of {', '.join(PYTHONS)}")
    test = bool(payload.get("test"))
    roles = ["production", "test"] if test else ["production"]
    repos, names = [], set()
    for row in payload.get("repositories") or []:
        repo_name, url = str(row.get("name") or "").strip(), str(row.get("url") or "").strip()
        if not repo_name and not url:
            continue
        branches = {}
        for role in roles:
            branch = str(row.get(f"{role}_branch") or "").strip() or str(row.get("production_branch") or "").strip()
            check_repository(repo_name, url, branch)
            branches[role] = branch
        if repo_name in names:
            raise JobFailed(f"two repositories named {repo_name}")
        names.add(repo_name)
        repos.append(RepoSpec(repo_name, url, branches))
    if not repos or repos[0].name != "odoo":
        raise JobFailed("the first repository is Odoo's, named odoo (https://github.com/odoo/odoo.git)")
    databases = {}
    for role in roles:
        db = str((payload.get("databases") or {}).get(role) or "").strip() or f"{name}_{odoohelper.ROLES[role]}"
        if not DATABASE.fullmatch(db):
            raise JobFailed(f"{db!r} is not a database name (letters, digits _ . -)")
        databases[role] = db
    if len(set(databases.values())) != len(databases):
        raise JobFailed("production and test need two databases")
    return ServerSpec(name, version, test, repos, databases)


def _version(path: Path) -> tuple[int, int] | None:
    try:
        out = subprocess.run([str(path), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        major, minor = out.split(".")
        return int(major), int(minor)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def pythons() -> list[tuple[Path, tuple[int, int]]]:
    """The Pythons the helper takes (python3.N of its folders) and their versions."""
    found, seen = [], set()
    for base in odoohelper.PYTHON_DIRS:
        if not base.is_dir():
            continue
        for path in sorted(base.glob("python3*")):
            if not odoohelper.PYTHON_NAME.fullmatch(path.name) or not path.is_file():
                continue
            real = path.resolve()
            if real in seen:
                continue
            version = _version(path)
            if version is not None:
                seen.add(real)
                found.append((path, version))
    return found


def python_for(version: str, found: list[tuple[Path, tuple[int, int]]] | None = None) -> Path | None:
    """The newest Python the Odoo version runs on, the machine's before OmniaCLI's own."""
    low, high = PYTHONS[version]
    fitting = [(v, not str(p).startswith("/opt/"), p) for p, v in (pythons() if found is None else found)
               if low <= v <= high]
    if not fitting:
        return None
    return max(fitting, key=lambda f: (f[1], f[0]))[2]


def missing_packages() -> list[str]:
    """The Debian packages of PACKAGES not installed (dpkg-query)."""
    try:
        out = subprocess.run(["dpkg-query", "-W", "-f", "${Package} ${db:Status-Abbrev}\n", *PACKAGES],
                             capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    installed = {line.split()[0] for line in out.splitlines() if len(line.split()) > 1 and line.split()[1] == "ii"}
    return [p for p in PACKAGES if p not in installed]


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def used_ports() -> set[int]:
    """The ports of the Odoo configs of the servers made here (stopped ones too)."""
    ports = set()
    for conf in odoohelper.BASE.glob("*/*/odoo.conf") if odoohelper.BASE.is_dir() else []:
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(conf, encoding="utf-8")
        except (OSError, configparser.Error):
            continue
        for key in ("http_port", "gevent_port"):
            value = parser.get("options", key, fallback="")
            if value.isdigit():
                ports.add(int(value))
    return ports


def free_ports(count: int, taken: set[int] | None = None) -> list[tuple[int, int]]:
    """count pairs (http, gevent) that nothing listens on and no config here names."""
    taken = set(used_ports() if taken is None else taken)
    pairs, http = [], FIRST_PORT
    while len(pairs) < count and http < 65000:
        pair = (http, http + GEVENT_OFFSET)
        if not taken & set(pair) and all(_port_free(p) for p in pair):
            pairs.append(pair)
            taken |= set(pair)
        http += PORT_STEP
    if len(pairs) < count:
        raise JobFailed("no free ports for Odoo")
    return pairs


def addons_folders(repo: Path) -> list[Path]:
    """The folders of a repository that hold Odoo modules: Odoo's own addons,
    the repository itself, else its folders (two levels) that hold modules."""
    def has_modules(path: Path) -> bool:
        return any((child / "__manifest__.py").is_file() for child in path.iterdir() if child.is_dir())

    if (repo / "odoo-bin").is_file():
        return [repo / "addons"]
    if has_modules(repo):
        return [repo]
    found = []
    for child in sorted(p for p in repo.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if has_modules(child):
            found.append(child)
        else:
            found += [g for g in sorted(p for p in child.iterdir() if p.is_dir() and not p.name.startswith("."))
                      if has_modules(g)]
    return found


def addons_path(repos: list[Path]) -> list[Path]:
    """Enterprise first (its modules replace some of Odoo's), then Odoo's
    addons, then the others in their order: as on the first server made by hand."""
    odoo = [r for r in repos if (r / "odoo-bin").is_file()]
    enterprise = [r for r in repos if r.name == "enterprise" and r not in odoo]
    others = [r for r in repos if r not in odoo and r not in enterprise]
    paths = []
    for repo in enterprise + odoo + others:
        paths += addons_folders(repo)
    return paths


def conf_text(server: str, role: str, database: str, ports: tuple[int, int], paths: list[Path],
              admin_passwd: str) -> str:
    """odoo.conf of a role, as made by hand on the first server: Odoo on
    127.0.0.1 behind a proxy, one database, the database list hidden."""
    base = folder(server, role)
    joined = ",\n    ".join(str(p) for p in paths)
    return ("[options]\n"
            f"addons_path = {joined}\n"
            f"data_dir = {base / 'data'}\n"
            f"logfile = {base / 'log' / 'odoo.log'}\n"
            "db_user = odoo\n"
            f"db_name = {database}\n"
            f"dbfilter = ^{re.escape(database)}$\n"
            "list_db = False\n"
            "http_interface = 127.0.0.1\n"
            f"http_port = {ports[0]}\n"
            f"gevent_port = {ports[1]}\n"
            "proxy_mode = True\n"
            f"workers = {WORKERS[role]}\n"
            f"admin_passwd = {admin_passwd}\n")


def write_file(path: Path, text: str, mode: int = 0o640) -> None:
    """A file of OmniaCLI's (its group odoo, from the folder's setgid)."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.chmod(mode)
    tmp.replace(path)


def set_addons_path(conf: Path, paths: list[Path]) -> None:
    """The addons_path of an odoo.conf made here, the rest kept as it is."""
    lines = conf.read_text(encoding="utf-8").splitlines()
    out, skipping = [], False
    joined = ",\n    ".join(str(p) for p in paths)
    for line in lines:
        if skipping and line[:1] in (" ", "\t"):
            continue
        skipping = False
        if re.match(r"addons_path\s*=", line):
            out.append(f"addons_path = {joined}")
            skipping = True
            continue
        out.append(line)
    write_file(conf, "\n".join(out) + "\n")


async def pip_install(job: Job, venv_bin: Path, args: list[str], run_as: str | None) -> None:
    await run(job, as_user(run_as, [venv_bin / "python", "-m", "pip", "install", "--disable-pip-version-check", *args]),
              timeout=PIP_TIMEOUT)


def helper(*args: str) -> list[str]:
    return ["sudo", "-n", str(OMNIACLI_COMMAND), "odoo-helper", *args]


async def call_helper(job: Job, *args: str) -> None:
    code = await run(job, helper(*args), check=False, timeout=HELPER_TIMEOUT)
    if code:
        raise JobFailed(f"odoo-helper {args[0]} failed (above); if sudo refused it: {HINT}")


async def allowed() -> str | None:
    """Why the helper cannot be run (sudo refuses it, or it is not set up); None: it can."""
    code, out = await capture(["sudo", "-n", "-l", str(OMNIACLI_COMMAND), "odoo-helper", "remove", "x", "test"],
                              timeout=10)
    return None if code == 0 else HINT


async def clone(job: Job, target: Path, url: str, branch: str, git_options: tuple) -> None:
    """The whole repository (every branch: the merge of test into production
    fetches the tested commit), its submodules, with the server's credentials."""
    job.log(f"--- clone {url} ({branch}) into {target}")
    await run(job, ["git", *git_options, "clone", "--branch", branch, "--recurse-submodules", "--", url,
                    str(target)], timeout=CLONE_TIMEOUT)


async def checkout(job: Job, repo: Path, branch: str, git_options: tuple) -> None:
    await run(job, ["git", *git_options, "checkout", branch], cwd=repo)
    await run(job, ["git", *git_options, "submodule", "update", "--init", "--recursive"], cwd=repo)


async def make_database(job: Job, server: str, role: str, database: str) -> None:
    """The database, Odoo's base module only, made as odoo (its PostgreSQL
    role owns it); Odoo's log goes to the role's log, its tail shown on failure."""
    base = folder(server, role)
    job.log(f"--- database {database}: Odoo's base module")
    code = await run(job, as_user("odoo", [base / "venv" / "bin" / "python", base / "repos" / "odoo" / "odoo-bin",
                                           "-c", base / "odoo.conf", "-d", database, "-i", "base",
                                           "--stop-after-init", "--no-http"]),
                     check=False, timeout=DATABASE_TIMEOUT)
    if code:
        log = base / "log" / "odoo.log"
        try:
            job.log("\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]))
        except OSError:
            pass
        raise JobFailed(f"the database {database} was not made (Odoo's log above)")


async def drop_database(job: Job, database: str) -> None:
    await run(job, as_user("odoo", ["psql", "-X", "-d", "postgres", "-c",
                                    f'DROP DATABASE IF EXISTS "{database}"']), check=False, timeout=120)


async def wait_up(job: Job, port: int) -> None:
    """Odoo answers on its port (its login page), or the job fails."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + UP_TIMEOUT
    while loop.time() < deadline:
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
            writer.write(b"GET /web/login HTTP/1.0\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), 30)
            writer.close()
            if line.split()[1:2] in ([b"200"], [b"303"]):
                job.log(f"--- Odoo answers on 127.0.0.1:{port}")
                return
        except (OSError, asyncio.TimeoutError, IndexError):
            pass
        await asyncio.sleep(3)
    raise JobFailed(f"Odoo did not answer on 127.0.0.1:{port} within {UP_TIMEOUT} s: see its log")


def server_data(spec: ServerSpec) -> dict:
    """{server: its data} as the servers file holds them: live, restarted by
    its unit, run as odoo; the test a server of its own whose parent is the production."""
    found = {}
    for role in spec.roles:
        base = folder(spec.name, role)
        data = {"status": "active", "type": "odoo", "stage": role}
        if role != "production":
            data["parent"] = spec.name
        found[spec.server_of(role)] = data
        data[role] = {
            "database": spec.databases[role],
            "odoo_config": str(base / "odoo.conf"),
            "venv_bin": str(base / "venv" / "bin"),
            "odoo_bin": str(base / "repos" / "odoo" / "odoo-bin"),
            "update_modules": True,
            "log_file": str(base / "log" / "odoo.log"),
            "restart": {"type": "systemd", "service": odoohelper.unit_name(spec.name, role).removesuffix(".service"),
                        "sudo": True},
            "run_as": odoohelper.ODOO_USER,
            "auto_update": {"enabled": False, "interval_minutes": 10},
            "repositories": [{"name": r.name, "path": str(base / "repos" / r.name), "remote": "origin",
                              "branch": r.branches[role]} for r in spec.repositories],
        }
    return found


async def create(job: Job, spec: ServerSpec, git_options: tuple, save) -> None:
    """The job of the wizard: each role prepared by the helper, cloned (test:
    a copy of production's clones, then its branches), its venv filled, its
    odoo.conf, its database; then the servers saved live (save({name: data}),
    a coroutine giving {name: Server}), its units started and Odoo answering. A step that fails takes
    away what was made (the databases, the helper's roles)."""
    pairs = free_ports(len(spec.roles))
    spec.ports = dict(zip(spec.roles, pairs))
    python = spec.python
    job.log(f"--- {spec.name}: Odoo {spec.version}, Python {python}, "
            + ", ".join(f"{r} {spec.databases[r]} on 127.0.0.1:{spec.ports[r][0]}" for r in spec.roles))
    prepared, databases = [], []
    try:
        for role in spec.roles:
            base = folder(spec.name, role)
            await call_helper(job, "prepare", spec.name, role, python)
            prepared.append(role)
            repos = []
            for repo in spec.repositories:
                target = base / "repos" / repo.name
                if role == "production":
                    await clone(job, target, repo.url, repo.branches[role], git_options)
                else:
                    source = folder(spec.name, "production") / "repos" / repo.name
                    job.log(f"--- copy {source} into {target}")
                    await run(job, ["cp", "-a", "--", str(source), str(target)])
                    if repo.branches[role] != repo.branches["production"]:
                        await checkout(job, target, repo.branches[role], git_options)
                repos.append(target)
            venv_bin = base / "venv" / "bin"
            await pip_install(job, venv_bin, ["--upgrade", "pip", "wheel"], "odoo")
            files = [r / "requirements.txt" for r in repos if (r / "requirements.txt").is_file()]
            job.log("--- requirements: " + ", ".join(map(str, files)))
            await pip_install(job, venv_bin, [*(a for f in files for a in ("-r", str(f))), CLI_PACKAGE], "odoo")
            paths = addons_path(repos)
            job.log("--- addons_path: " + ", ".join(map(str, paths)))
            write_file(base / "odoo.conf", conf_text(spec.name, role, spec.databases[role], spec.ports[role], paths,
                                                     secrets.token_urlsafe(24)))
            databases.append(spec.databases[role])
            await make_database(job, spec.name, role, spec.databases[role])
        saved = await save(server_data(spec))
        for role in spec.roles:
            await ops.restart(job, saved[spec.server_of(role)].instances[role])
            await wait_up(job, spec.ports[role][0])
    except BaseException:
        job.log("--- the creation failed: what was made is taken away")
        for db in databases:
            await drop_database(job, db)
        for role in reversed(prepared):
            await run(job, helper("remove", spec.name, role), check=False, timeout=HELPER_TIMEOUT)
        raise
    job.log(f"--- {', '.join(spec.server_of(r) for r in spec.roles)} live: " + ", ".join(
        f"{spec.server_of(role)} ({role}) http://127.0.0.1:{spec.ports[role][0]} (database {spec.databases[role]}, user admin, password admin)"
        for role in spec.roles))


async def add_repository(job: Job, server, name: str, url: str, branches: dict[str, str], git_options: tuple,
                         set_repositories) -> None:
    """A repository more on a server made here: cloned into each role (test: on
    its branch), named in each odoo.conf, its requirements installed, the
    server's repositories saved (set_repositories), each role restarted. A step
    that fails puts the odoo.conf back and deletes the clones."""
    roles = [r for r in ("production", "test") if server.instances.get(r)]
    cloned, confs = {}, {}
    try:
        for role in roles:
            inst = server.instances[role]
            target = instance_folder(inst) / "repos" / name
            if target.exists():
                raise JobFailed(f"{target} exists already")
            await clone(job, target, url, branches[role], git_options)
            cloned[role] = target
        for role in roles:
            inst = server.instances[role]
            conf = inst.options.odoo_config
            confs[role] = conf.read_text(encoding="utf-8")
            repos = [r.path for r in inst.repositories] + [cloned[role]]
            set_addons_path(conf, addons_path(repos))
            if (cloned[role] / "requirements.txt").is_file():
                await pip_install(job, inst.options.venv_bin, ["-r", str(cloned[role] / "requirements.txt")],
                                  inst.run_as)
        done = await set_repositories(server.name, {role: [
            *({"name": r.name, "path": str(r.path), "branch": r.branch, "remote": r.remote}
              for r in server.instances[role].repositories),
            {"name": name, "path": str(cloned[role]), "branch": branches[role], "remote": "origin"}]
            for role in roles})
    except BaseException:
        for role, text in confs.items():
            write_file(server.instances[role].options.odoo_config, text)
        for target in cloned.values():
            shutil.rmtree(target, ignore_errors=True)
        raise
    for role in roles:
        await ops.restart(job, done.instances[role])
    job.log(f"{name} is in {server.name}: install its modules from Odoo's Apps")


async def remove_repository(job: Job, server, name: str, set_repositories) -> None:
    """A repository out of a server made here: out of each odoo.conf and of
    the server, each role restarted, its clones deleted. Odoo's own is kept."""
    if name == "odoo":
        raise JobFailed("Odoo's own repository stays")
    roles = [r for r in ("production", "test") if server.instances.get(r)]
    kept = {role: [r for r in server.instances[role].repositories if r.name != name] for role in roles}
    for role in roles:
        set_addons_path(server.instances[role].options.odoo_config, addons_path([r.path for r in kept[role]]))
    targets = {role: instance_folder(server.instances[role]) / "repos" / name for role in roles}
    done = await set_repositories(server.name, {role: [
        {"name": r.name, "path": str(r.path), "branch": r.branch, "remote": r.remote} for r in kept[role]]
        for role in roles})
    for role in roles:
        await ops.restart(job, done.instances[role])
        if targets[role].exists():
            shutil.rmtree(targets[role], ignore_errors=True)
    job.log(f"{name} removed from {server.name}")


# --- a test or develop server made of a production made here (docs/environments.md) -----------

CHILD_STAGES = ("test", "develop")


@dataclass
class ChildSpec:
    parent: str
    name: str
    stage: str
    # {repository of the production: the branch the child checks out}
    branches: dict[str, str]
    database: str
    # a neutralized copy of production's database (Odoo before 20), else an empty one
    copy_data: bool
    python: str = ""


def default_child_name(parent: str, stage: str, taken: set[str]) -> str:
    """<parent>-test or <parent>-dev, then -2, -3... when taken."""
    base = f"{parent}-{'test' if stage == 'test' else 'dev'}"
    name, number = base, 2
    while name in taken or (odoohelper.BASE / name).exists():
        name, number = f"{base}-{number}", number + 1
    return name


def odoo_major(inst) -> int | None:
    """The major version of a server made here: version_info of odoo/release.py
    beside its odoo-bin (as the Odoo plugin reads it; the core does not import it)."""
    odoo_bin = getattr(inst.options, "odoo_bin", None)
    try:
        text = (Path(odoo_bin).parent / "odoo" / "release.py").read_text(encoding="utf-8") if odoo_bin else ""
    except OSError:
        return None
    found = re.search(r"^version_info\s*=\s*\((\d+)", text, re.M)
    return int(found.group(1)) if found else None


def can_copy(production) -> str | None:
    """Why the production's database cannot be copied into a new server, None: it can.
    The restore of Odoo 20 and later is refused everywhere here (not verified)."""
    major = odoo_major(production)
    if major is None:
        return "the Odoo version of the production is not known"
    if major >= 20:
        return f"Odoo {major}: a database is not restored into Odoo 20 and later here (not verified)"
    return None


def parse_child(parent, payload: dict, taken: set[str], databases: set[str]) -> ChildSpec:
    """The dialog's request on production parent, checked; JobFailed says what is wrong.
    databases: the databases of the servers already here."""
    stage = str(payload.get("stage") or "")
    if stage not in CHILD_STAGES:
        raise JobFailed(f"stage {stage!r}: one of {', '.join(CHILD_STAGES)}")
    name = str(payload.get("name") or "").strip()
    if not SERVER_NAME.fullmatch(name) or len(name) > odoohelper.MAX_NAME or ".." in name:
        raise JobFailed(f"{name!r} is not a server name (letters, digits . _ -, 64 at most)")
    if name in taken:
        raise JobFailed(f"a server {name} exists already")
    if (odoohelper.BASE / name).exists():
        raise JobFailed(f"{odoohelper.BASE / name} exists already")
    wanted = payload.get("branches") or {}
    branches = {}
    for repo in parent.production.repositories:
        branch = str(wanted.get(repo.name) or "").strip() or repo.branch
        if not BRANCH.fullmatch(branch) or branch.startswith(("-", "/")) or ".." in branch:
            raise JobFailed(f"[{repo.name}] {branch!r} is not a branch name")
        branches[repo.name] = branch
    database = str(payload.get("database") or "").strip() or name.replace("-", "_").replace(".", "_")
    if not DATABASE.fullmatch(database):
        raise JobFailed(f"{database!r} is not a database name (letters, digits _ . -)")
    if database in databases:
        raise JobFailed(f"the database {database} is another server's")
    copy_data = str(payload.get("data") or "copy") == "copy"
    if copy_data:
        problem = can_copy(parent.production)
        if problem:
            raise JobFailed(f"no copy of production's database: {problem}; choose an empty database")
    return ChildSpec(parent.name, name, stage, branches, database, copy_data)


def python_of(production) -> str | None:
    """The Python production's venv was made with (pyvenv.cfg), for the same in the new server."""
    try:
        text = (production.options.venv_bin.parent / "pyvenv.cfg").read_text(encoding="utf-8")
    except OSError:
        return None
    found = re.search(r"^executable\s*=\s*(\S+)\s*$", text, re.M)
    return found.group(1) if found else None


def child_data(spec: ChildSpec, production) -> dict:
    """The new server as the servers file holds it: live, its instance under
    test, restarted by its unit odoo-<name>-test, run as odoo."""
    base = folder(spec.name, "test")
    return {
        "status": "active", "type": "odoo", "stage": spec.stage, "parent": spec.parent,
        "test": {
            "database": spec.database,
            "odoo_config": str(base / "odoo.conf"),
            "venv_bin": str(base / "venv" / "bin"),
            "odoo_bin": str(base / "repos" / "odoo" / "odoo-bin"),
            "update_modules": True,
            "log_file": str(base / "log" / "odoo.log"),
            "restart": {"type": "systemd", "service": odoohelper.unit_name(spec.name, "test").removesuffix(".service"),
                        "sudo": True},
            "run_as": odoohelper.ODOO_USER,
            "auto_update": {"enabled": False, "interval_minutes": 10},
            "repositories": [{"name": r.name, "path": str(base / "repos" / r.name), "remote": r.remote,
                              "branch": spec.branches[r.name]} for r in production.repositories],
        },
    }


async def make_child(job: Job, spec: ChildSpec, production, git_options: tuple, backup_dir: Path,
                     parse, save) -> None:
    """The job of New test / New develop: the helper prepares <name>/test
    (venv with production's Python, unit, sudoers); production's clones are
    copied and fetched, each on its branch; its requirements; odoo.conf on
    free ports; the database a neutralized copy of production's (a new
    backup of it restored by the plugin) or Odoo's base module; then the
    server saved live (save({name: data})), started, answering. parse(data)
    gives the server before it is saved (the restore needs its instance). A
    step that fails takes away what was made."""
    ports = free_ports(1)[0]
    base = folder(spec.name, "test")
    job.log(f"--- {spec.name}: {spec.stage} server of {spec.parent}, Python {spec.python}, database "
            f"{spec.database} ({'a neutralized copy of production' if spec.copy_data else 'empty'}) "
            f"on 127.0.0.1:{ports[0]}")
    prepared = database = False
    try:
        await call_helper(job, "prepare", spec.name, "test", spec.python)
        prepared = True
        repos = []
        for repo in production.repositories:
            target = base / "repos" / repo.name
            job.log(f"--- copy {repo.path} into {target}")
            await run(job, ["cp", "-a", "--", str(repo.path), str(target)])
            await run(job, ["git", *git_options, "fetch", repo.remote], cwd=target, timeout=CLONE_TIMEOUT)
            branch = spec.branches[repo.name]
            if branch != repo.branch:
                code, _ = await capture(["git", "rev-parse", "--verify", "-q", f"refs/remotes/{repo.remote}/{branch}"],
                                        cwd=target)
                if code:
                    raise JobFailed(f"[{repo.name}] no branch {branch} on {repo.remote}: push it first")
                await checkout(job, target, branch, git_options)
            repos.append(target)
        venv_bin = base / "venv" / "bin"
        await pip_install(job, venv_bin, ["--upgrade", "pip", "wheel"], "odoo")
        files = [r / "requirements.txt" for r in repos if (r / "requirements.txt").is_file()]
        job.log("--- requirements: " + ", ".join(map(str, files)))
        await pip_install(job, venv_bin, [*(a for f in files for a in ("-r", str(f))), CLI_PACKAGE], "odoo")
        paths = addons_path(repos)
        job.log("--- addons_path: " + ", ".join(map(str, paths)))
        write_file(base / "odoo.conf", conf_text(spec.name, "test", spec.database, ports, paths,
                                                 secrets.token_urlsafe(24)))
        data = child_data(spec, production)
        database = True
        if spec.copy_data:
            backup_zip = await ops.backup(job, production, backup_dir)
            await production.plugin.restore(job, parse(data).test, backup_zip, {"neutralize": True})
        else:
            await make_database(job, spec.name, "test", spec.database)
        saved = await save({spec.name: data})
        if not spec.copy_data:
            # the restore of a copy started it already
            await ops.restart(job, saved[spec.name].test)
        await wait_up(job, ports[0])
    except BaseException:
        job.log("--- the creation failed: what was made is taken away")
        if database:
            await drop_database(job, spec.database)
        if prepared:
            await run(job, helper("remove", spec.name, "test"), check=False, timeout=HELPER_TIMEOUT)
        raise
    job.log(f"--- {spec.name} is live: http://127.0.0.1:{ports[0]} (database {spec.database}"
            + (", a neutralized copy of production: its users and passwords" if spec.copy_data
               else ", user admin, password admin") + ")")


# --- deleting a test or develop server made here (docs/environments.md) ---------------------


def helper_role(inst) -> tuple[str, str]:
    """The helper's (server, role) of an instance made here, from its folder:
    <base>/<server>/<prod|test>. A test split from its pair, or made by the
    wizard beside its production, is <production>/test, not <name>/test."""
    found = instance_folder(inst)
    roles = {folder_name: role for role, folder_name in odoohelper.ROLES.items()}
    return found.parent.name, roles[found.name]


def can_delete(server) -> str | None:
    """Why Delete server is not offered for server, None: it is."""
    if server.stage not in CHILD_STAGES:
        return f"{server.name} is a production: only a test or develop server is deleted here"
    if server.production is not None or server.test is None:
        return f"{server.name} has not one test instance"
    if not managed(server):
        return f"{server.name} was not made by OmniaCLI"
    return None


async def delete_child(job: Job, server, backup_dir: Path, backup: bool, shared_database: bool, forget) -> None:
    """The job of Delete server: a last backup when asked (it stays in its
    backup folder), the helper's remove (the unit stopped and taken away, the
    folder, the sudoers lines), the database dropped (not when another server
    names it too), then the server out of the servers file (forget())."""
    inst = server.test
    database = str(inst.options.database)
    if backup:
        await ops.backup(job, inst, backup_dir)
    helper_server, role = helper_role(inst)
    job.log(f"--- remove {instance_folder(inst)} and the unit {odoohelper.unit_name(helper_server, role)}")
    await call_helper(job, "remove", helper_server, role)
    if shared_database:
        job.log(f"--- the database {database} is kept: another server names it")
    else:
        job.log(f"--- drop the database {database}")
        code = await run(job, as_user("odoo", ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c",
                                               f'DROP DATABASE IF EXISTS "{database}"']),
                         check=False, timeout=120)
        if code:
            raise JobFailed(f"the database {database} was not dropped (above): the server stays in the list, "
                            f"its folder and unit are gone")
    await forget()
    kept = backup_dir / server.name
    job.log(f"--- {server.name} is deleted" + (f"; its backups stay in {kept}" if kept.exists() else ""))
