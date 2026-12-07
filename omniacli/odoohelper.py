# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The root helper of the Odoo servers OmniaCLI creates (docs/odoo_servers.md),
run through sudo by OmniaCLI's user, allowed with OMNIACLI_ODOO_SERVERS=1 in
/etc/default/omniacli:

    omniacli odoo-helper setup <OmniaCLI's user>     (the package, as root)
    omniacli odoo-helper prepare <server> <role> <python>
    omniacli odoo-helper remove <server> <role>

Every server lives in BASE/<server>/<prod|test>/ (production, test):

    repos/      the git working copies       OmniaCLI's user, group odoo
    venv/       the virtual environment      odoo (pip runs as odoo)
    data/       Odoo's data_dir (filestore)  odoo only
    log/        Odoo's log                   odoo, group of OmniaCLI's user
    odoo.conf   written by OmniaCLI          OmniaCLI's user, group odoo, 640

Odoo runs as the system user odoo (never OmniaCLI's user: a module of Odoo
would read OmniaCLI's tokens and git credentials), in a systemd unit
odoo-<server>-<prod|test>.service that this helper writes: its ExecStart is
always <venv>/bin/python <repos>/odoo/odoo-bin -c <odoo.conf> of its own
folder, with names checked here, never a path or a unit name the caller
gives. A template unit (odoo@.service) is not used: its %I may hold "../",
and a sudoers line with a * lets more units through (verified 2026-12-03).

setup: the user odoo (made when missing, no login), BASE (OmniaCLI's user,
group odoo, 2750), the PostgreSQL role odoo (CREATEDB, peer login) when
PostgreSQL is installed, and the sudoers file. prepare: the folders of a role,
its venv (made as odoo with the Python given: a python3[.N] of root's in
/usr/bin, /usr/local/bin or OmniaCLI's bundled Python), its unit, enabled at
boot but not started (OmniaCLI starts it after the database), and the
sudoers lines OmniaCLI then uses: run_as odoo for the venv's programs, and
systemctl start, stop and restart of the unit, each written out (no *); no
psql (Carlo, 07/12/2026). remove: the unit stopped and removed, the role's
folder deleted, the sudoers lines gone. drop-database: DROP DATABASE IF
EXISTS of a checked name as odoo, the one database command OmniaCLI's user
has (a server deleted, a creation that failed).
remove may also be run by root itself, to delete a server by hand.

What the helper made is listed in STATE/servers.json (root's): the sudoers
file is written again from it, and a role it did not make is never removed.
"""

from __future__ import annotations

import contextlib
import fcntl
import grp
import json
import os
import pwd
import re
import shutil
import stat
import sys
from pathlib import Path

from . import workspacehelper as wh
from .composehelper import ENV, HelperError
from .config import SERVER_NAME

BASE = Path("/opt/omniacli/servers")
STATE = Path("/var/lib/omniacli-odoo")
SUDOERS = Path("/etc/sudoers.d/omniacli-odoo-servers")
ODOO_USER = "odoo"
# OmniaCLI's roles and their folders (as on the first server made by hand)
ROLES = {"production": "prod", "test": "test"}
UNIT_PREFIX = "odoo-"
PYTHON_NAME = re.compile(r"python3(\.\d{1,2})?")
PYTHON_DIRS = (Path("/usr/bin"), Path("/usr/local/bin"), Path("/opt/omniacli/python/bin"))
MAX_NAME = 64


def _server(name: str) -> str:
    if not SERVER_NAME.fullmatch(name) or len(name) > MAX_NAME or ".." in name:
        raise HelperError(f"{name!r} is not a server name (letters, digits . _ -, 64 at most)")
    return name


def _role(role: str) -> str:
    if role not in ROLES:
        raise HelperError(f"{role!r} is not a role ({', '.join(ROLES)})")
    return role


def unit_name(server: str, role: str) -> str:
    return f"{UNIT_PREFIX}{_server(server)}-{ROLES[_role(role)]}.service"


def role_folder(server: str, role: str) -> Path:
    return BASE / _server(server) / ROLES[_role(role)]


def _state() -> dict:
    try:
        data = json.loads((STATE / "servers.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"user": None, "roles": []}
    except (OSError, ValueError) as exc:
        raise HelperError(f"cannot read {STATE / 'servers.json'}: {exc}") from None
    roles = [[str(s), str(r)] for s, r in data.get("roles", []) if r in ROLES and SERVER_NAME.fullmatch(str(s))]
    return {"user": data.get("user"), "roles": roles}


def _save_state(state: dict) -> None:
    wh._write(STATE / "servers.json", json.dumps(state, indent=1, sort_keys=True) + "\n", mode=0o600)


class _Lock:
    """One helper at a time changes the state, the units and the sudoers file."""

    def __enter__(self):
        if STATE.is_symlink():
            raise HelperError(f"{STATE} is a symbolic link")
        STATE.mkdir(mode=0o700, exist_ok=True)
        os.chown(STATE, 0, 0)
        os.chmod(STATE, 0o700)
        self.fd = os.open(STATE / ".lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)


def _entry(name: str) -> pwd.struct_passwd:
    try:
        return pwd.getpwnam(name)
    except KeyError:
        raise HelperError(f"no user {name}") from None


def _caller(state: dict, root_too: bool = False) -> pwd.struct_passwd:
    """OmniaCLI's user: the one setup was given, and the one who called sudo
    (root_too: or root itself, not through sudo, which always sets SUDO_USER)."""
    if not state.get("user"):
        raise HelperError("the Odoo servers are not set up on this machine: as root, set "
                          "OMNIACLI_ODOO_SERVERS=1 in /etc/default/omniacli and run dpkg-reconfigure omniacli")
    called = os.environ.get("SUDO_USER")
    if root_too and called is None:
        return _entry(state["user"])
    if called != state["user"]:
        raise HelperError(f"only {state['user']} (OmniaCLI's user) may run it through sudo, not {called or 'root'}")
    return _entry(state["user"])


def _odoo_user() -> pwd.struct_passwd:
    try:
        return pwd.getpwnam(ODOO_USER)
    except KeyError:
        pass
    try:
        grp.getgrnam(ODOO_USER)
        group = ("--gid", ODOO_USER)
    except KeyError:
        group = ("--user-group",)
    wh._run("useradd", "--system", *group, "--home-dir", str(BASE), "--no-create-home",
            "--shell", "/usr/sbin/nologin", "--comment", "Odoo (OmniaCLI)", ODOO_USER)
    return pwd.getpwnam(ODOO_USER)


def _folder(path: Path, uid: int, gid: int, mode: int) -> None:
    """path made, or kept when it is a folder (never a link), then given to uid:gid with mode.

    Walked from BASE's parent (root's, checked by _base) one folder at a time, each opened without following a
    link and the next one found in it: the owner of BASE, who may rename what is in it, cannot swap a folder for a
    link between the check and the chown (merge of 07/12/2026, review: a link to /etc chowned by root)."""
    parts = path.relative_to(BASE.parent).parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(BASE.parent, flags)
    try:
        for i, part in enumerate(parts):
            if i == len(parts) - 1:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, mode & 0o777, dir_fd=fd)
            try:
                inner = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise HelperError(f"{path}: {part} is not a folder (a link, or nothing): {exc.strerror}") from None
            os.close(fd)
            fd = inner
        os.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _base(user: pwd.struct_passwd, odoo: pwd.struct_passwd) -> None:
    """BASE, below a parent of root's that nobody else may write."""
    parent = BASE.parent
    if parent.is_symlink() or not parent.is_dir():
        raise HelperError(f"{parent} is not a folder")
    st = parent.stat()
    if st.st_uid != 0 or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise HelperError(f"{parent} must be root's and written by nobody else")
    _folder(BASE, user.pw_uid, odoo.pw_gid, 0o2750)


def _psql_roles(sql: str) -> str:
    return wh._run("runuser", "-u", "postgres", "--", "psql", "-XtAc", sql).strip()


def _postgres(required: bool) -> str:
    """The PostgreSQL role odoo (CREATEDB, its login peer on the socket)."""
    try:
        pwd.getpwnam("postgres")
    except KeyError:
        if required:
            raise HelperError("PostgreSQL is not installed: as root, apt install postgresql") from None
        return "not installed"
    if shutil.which("psql", path=ENV["PATH"]) is None:
        if required:
            raise HelperError("psql is not installed: as root, apt install postgresql-client")
        return "no psql"
    try:
        if _psql_roles(f"SELECT 1 FROM pg_roles WHERE rolname = '{ODOO_USER}'") == "1":
            return "role odoo"
        wh._run("runuser", "-u", "postgres", "--", "createuser", "--createdb", ODOO_USER)
    except HelperError as exc:
        if required:
            raise HelperError(f"PostgreSQL: {exc} (is it running?)") from None
        return f"not reached: {exc}"
    return "role odoo made"


def _sudoers_text(user: str, roles: list[list[str]]) -> str:
    """The lines of the servers made here: each role's venv as odoo (Odoo, its scripts), its unit's start, stop and
    restart. No psql (Carlo, 07/12/2026): a database is dropped by this helper (drop_database), nothing else."""
    systemctl = shutil.which("systemctl", path=ENV["PATH"]) or "/usr/bin/systemctl"
    lines = ["# Written by omniacli odoo-helper from the Odoo servers it made (docs/odoo_servers.md):",
             "# do not change it, it is written again at each server made or removed."]
    for server, role in sorted(roles):
        lines.append(f"{user} ALL=({ODOO_USER}) NOPASSWD:SETENV: {role_folder(server, role)}/venv/bin/")
        for action in ("start", "stop", "restart"):
            lines.append(f"{user} ALL=(root) NOPASSWD: {systemctl} --no-ask-password {action} "
                         f"{unit_name(server, role).removesuffix('.service')}")
    return "\n".join(lines) + "\n"


def _write_sudoers(state: dict) -> None:
    text = _sudoers_text(state["user"], state["roles"])
    tmp = SUDOERS.with_name(SUDOERS.name + ".new")
    wh._write(tmp, text, mode=0o440)
    try:
        wh._run("visudo", "-cf", str(tmp))
    except HelperError:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, SUDOERS)


def setup(user: str) -> dict:
    # dpkg sets it for the package's scripts; sudo's env_reset takes it from
    # whoever calls the helper through its sudoers line
    if os.environ.get("DPKG_MAINTSCRIPT_PACKAGE") != "omniacli":
        raise HelperError("setup is the package's: as root, dpkg-reconfigure omniacli")
    entry = _entry(user)
    if entry.pw_uid == 0:
        raise HelperError("OmniaCLI does not run as root")
    with _Lock():
        state = _state()
        state["user"] = user
        odoo = _odoo_user()
        _base(entry, odoo)
        postgres = _postgres(required=False)
        _save_state(state)
        _write_sudoers(state)
    return {"user": user, "base": str(BASE), "odoo": ODOO_USER, "postgres": postgres, "sudoers": str(SUDOERS)}


def _python(path: str) -> Path:
    """A Python of root's that the venv is made with (run as odoo)."""
    given = Path(path)
    if not given.is_absolute() or not PYTHON_NAME.fullmatch(given.name):
        raise HelperError(f"{path!r} is not a python3 (/usr/bin/python3.13...)")
    if given.parent not in PYTHON_DIRS:
        raise HelperError(f"{path} is not in {', '.join(map(str, PYTHON_DIRS))}")
    try:
        st = given.resolve(strict=True).stat()
    except OSError:
        raise HelperError(f"no {path}") from None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise HelperError(f"{path} must be a program of root's, written by nobody else")
    return given


def unit_text(server: str, role: str) -> str:
    folder = role_folder(server, role)
    return (f"# written by omniacli odoo-helper: Odoo of server {server}, {role} (docs/odoo_servers.md)\n"
            "[Unit]\n"
            f"Description=Odoo {server} {role} (OmniaCLI)\n"
            "After=network-online.target postgresql.service\n"
            "Wants=network-online.target postgresql.service\n"
            "[Service]\n"
            "Type=simple\n"
            f"User={ODOO_USER}\nGroup={ODOO_USER}\n"
            "WorkingDirectory=/\n"
            f"ExecStart={folder}/venv/bin/python {folder}/repos/odoo/odoo-bin -c {folder}/odoo.conf\n"
            "KillMode=mixed\nRestart=on-failure\nRestartSec=5\n"
            "[Install]\nWantedBy=multi-user.target\n")


def prepare(server: str, role: str, python: str) -> dict:
    server, role, interpreter = _server(server), _role(role), _python(python)
    with _Lock():
        state = _state()
        user = _caller(state)
        odoo = _odoo_user()
        _base(user, odoo)
        _postgres(required=True)
        known = [server, role] in state["roles"]
        top, folder = BASE / server, role_folder(server, role)
        if top.exists() and not known and not any(s == server for s, _ in state["roles"]):
            raise HelperError(f"{top} exists already, and was not made by OmniaCLI")
        if folder.exists() and not known:
            raise HelperError(f"{folder} exists already")
        _folder(top, user.pw_uid, odoo.pw_gid, 0o2750)
        _folder(folder, user.pw_uid, odoo.pw_gid, 0o2750)
        _folder(folder / "repos", user.pw_uid, odoo.pw_gid, 0o2750)
        _folder(folder / "data", odoo.pw_uid, odoo.pw_gid, 0o750)
        _folder(folder / "log", odoo.pw_uid, user.pw_gid, 0o2750)
        venv = folder / "venv"
        if not (venv / "bin" / "python").exists():
            _folder(venv, odoo.pw_uid, odoo.pw_gid, 0o755)
            wh._run("runuser", "-u", ODOO_USER, "--", str(interpreter), "-m", "venv", str(venv))
        if not known:
            state["roles"].append([server, role])
        _save_state(state)
        unit = unit_name(server, role)
        path = wh.SYSTEMD / unit
        text = unit_text(server, role)
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            wh._write(path, text)
            wh._run("systemctl", "daemon-reload")
        wh._run("systemctl", "enable", unit)
        _write_sudoers(state)
    return {"server": server, "role": role, "folder": str(folder), "venv_bin": str(venv / "bin"),
            "unit": unit.removesuffix(".service"), "run_as": ODOO_USER}


def _remove_tree(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        wh._run("chattr", "-R", "-i", str(path), check=False)
        shutil.rmtree(path)


def remove(server: str, role: str) -> dict:
    server, role = _server(server), _role(role)
    with _Lock():
        state = _state()
        _caller(state, root_too=True)
        if [server, role] not in state["roles"]:
            raise HelperError(f"{server} {role} was not made by OmniaCLI: not removed")
        unit = unit_name(server, role)
        wh._run("systemctl", "disable", "--now", unit, check=False)
        (wh.SYSTEMD / unit).unlink(missing_ok=True)
        wh._run("systemctl", "daemon-reload")
        _remove_tree(role_folder(server, role))
        state["roles"].remove([server, role])
        top = BASE / server
        if top.is_dir() and not top.is_symlink() and not any(top.iterdir()):
            top.rmdir()
        _save_state(state)
        _write_sudoers(state)
    return {"server": server, "role": role, "removed": True}


# a database Odoo made: PostgreSQL's ordinary name, never one of the cluster's own
DATABASE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}")
CLUSTER_DATABASES = frozenset({"postgres", "template0", "template1"})


def drop_database(database: str) -> dict:
    """The one database command of OmniaCLI's user (a server deleted, a creation failed): DROP DATABASE IF EXISTS
    of a checked name, as odoo, its owner. No other psql reaches odoo's role (Carlo, 07/12/2026)."""
    if not DATABASE_NAME.fullmatch(database) or database in CLUSTER_DATABASES:
        raise HelperError(f"{database!r} is not a database of an Odoo server")
    wh._run("runuser", "-u", ODOO_USER, "--", "psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "postgres",
            "-c", f'DROP DATABASE IF EXISTS "{database}"')
    return {"database": database, "dropped": True}


ACTIONS = {"setup": (setup, 1), "prepare": (prepare, 3), "remove": (remove, 2), "drop-database": (drop_database, 1)}


def run(argv: list[str]) -> dict:
    if not argv or argv[0] not in ACTIONS:
        raise HelperError(f"usage: odoo-helper {' | '.join(ACTIONS)} ...")
    action, count = ACTIONS[argv[0]]
    if len(argv) - 1 != count:
        raise HelperError(f"{argv[0]} takes {count} arguments (docs/odoo_servers.md)")
    if os.geteuid() != 0:
        raise HelperError("run it as root, through sudo")
    return action(*argv[1:])


def main(argv: list[str]) -> int:
    try:
        print(json.dumps(run(argv)))
    except HelperError as exc:
        print(f"odoo-helper: {exc}", file=sys.stderr)
        return 2
    return 0
