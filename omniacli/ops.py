# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The actions run on an instance: git pull, restart, start, stop, backup, merge.

What only a type of server knows (Odoo's module update, its backup, the
command of its process) its plugin does: instance.plugin."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import os
import re
import shlex
import signal
import subprocess
from pathlib import Path
from typing import Awaitable, Callable

from . import backupcheck, backupchoices, packages, private, zerodowntime
from .config import GIT_FENCE, Instance, Repository, Server, git_command
from .jobs import Job, JobFailed

# The environment of every program OmniaCLI runs. No git command may stop on
# a credential or passphrase prompt: there is no terminal (start_new_session)
# and git is told not to ask. OmniaCLI's own Python settings are left out:
# the programs of an instance's venv (Odoo, click-odoo, pip) must import that
# venv's packages, not OmniaCLI's (an IDE puts its venv in PYTHONPATH: Odoo
# then loaded OmniaCLI's cryptography with its own pyOpenSSL and failed on
# 'GEN_EMAIL', found 2026-10-21).
_OWN_PYTHON = ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")
_ENV = {**{k: v for k, v in os.environ.items() if k not in _OWN_PYTHON},
        "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
# a service can log very long lines (Odoo: tracebacks with data, SQL)
_LINE_LIMIT = 4 * 1024 * 1024
RESTART_TIMEOUT = 300
# a process OmniaCLI starts itself: seconds it must stay up to count as
# started, and seconds it has to stop on SIGTERM before SIGKILL
START_WAIT = 5
STOP_TIMEOUT = 60
# a command past its timeout gets SIGTERM (sudo passes it on to the command,
# SIGKILL it cannot), then SIGKILL after these seconds
KILL_WAIT = 10


# what as_user carries past sudo
SUDO_ENV = ("PYTHONPATH", "TMPDIR")


def as_user(run_as: str | None, cmd: list, env: dict | None = None) -> list:
    """cmd as the system user run_as, through sudo -n; sudo resets the
    environment, so a PYTHONPATH or TMPDIR of env goes on the command line
    (sudoers needs SETENV for it)."""
    if run_as is None:
        return cmd
    extra = [f"{k}={env[k]}" for k in SUDO_ENV if env and env.get(k)]
    return ["sudo", "-n", "-u", run_as, *extra, *cmd]


# where a command of another user runs when its caller names no folder: that
# user may not enter OmniaCLI's own (/var/lib/omniacli, mode 750), and a
# program that looks in its cwd (ezdxf for ./ezdxf.ini) then fails; "/" is
# what systemd gives a service without WorkingDirectory
OTHER_USER_CWD = Path("/")


def _cwd(cmd: list, cwd: Path | None) -> Path | None:
    """cwd, or OTHER_USER_CWD for a command of as_user without one."""
    if cwd is None and len(cmd) > 2 and Path(str(cmd[0])).name == "sudo" and "-u" in [str(c) for c in cmd[1:3]]:
        return OTHER_USER_CWD
    return cwd


def _program(cmd: list) -> str:
    """The name of the program a command runs, past sudo and its options."""
    args = [str(c) for c in cmd]
    if args and Path(args[0]).name == "sudo":
        args = args[1:]
        while args and (args[0].startswith("-") or "=" in args[0]):
            args = args[2:] if args[0] == "-u" else args[1:]
    if not args:
        return "sudo"
    if Path(args[0]).name == "env":
        # a fenced git command (config.git_command): env, its -u NAME and NAME=value, then git
        args = args[1:]
        while args and (args[0] == "-u" or "=" in args[0]):
            args = args[2:] if args[0] == "-u" else args[1:]
        if not args:
            return "env"
    name = Path(args[0]).name
    if name == "omniacli":
        # a root helper: its action too ("omniacli compose-helper next-start"), not only "omniacli"; the compose
        # helper's comes after the project (Restart.command: compose-helper <project> <action> ...)
        words = [a for a in args[1:] if not a.startswith("-")]
        if words[:1] == ["compose-helper"]:
            words = words[:1] + words[2:]
        return " ".join([name, *words[:2]])
    return name


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    """sig to the command's process group (started in a session of its own:
    its children too, pip's builds, Odoo's workers); to the command alone
    when the group cannot be signalled."""
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(sig)


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    """SIGTERM, SIGKILL after KILL_WAIT. A command of another user (sudo -u)
    gets the SIGTERM through sudo, which passes it on; the SIGKILL reaches
    only sudo: a program of that user that ignores SIGTERM keeps running."""
    _signal_group(proc, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), KILL_WAIT)
    except asyncio.TimeoutError:
        _signal_group(proc, signal.SIGKILL)
        await proc.wait()


async def run(
    job: Job,
    cmd: list[str],
    cwd: Path | None = None,
    check: bool = True,
    timeout: float | None = None,
    env: dict | None = None,
    stdin=None,
    stdout=None,
    redact: Callable[[str], str] | None = None,
) -> int:
    """Run a command, streaming its output into the job log. stdin: an open
    file it reads; stdout: an open file for its output, and then only its
    errors reach the log. redact: what the log says of each line, the command's
    and every one it prints (an off-site copy of a workspace's backup to the
    machine's destination: where that is never reaches the workspace's people)."""
    said = redact or (lambda text: text)
    shown, cwd = cwd, _cwd(cmd, cwd)
    job.log(said(f"$ {shlex.join(str(c) for c in cmd)}" + (f"   (in {shown})" if shown else "")))
    try:
        proc = await asyncio.create_subprocess_exec(
            *[str(c) for c in cmd],
            cwd=cwd,
            env=env or _ENV,
            stdin=asyncio.subprocess.DEVNULL if stdin is None else stdin,
            stdout=asyncio.subprocess.PIPE if stdout is None else stdout,
            stderr=asyncio.subprocess.STDOUT if stdout is None else asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=_LINE_LIMIT,
        )
    except OSError as exc:
        raise JobFailed(f"cannot run {cmd[0]}: {exc}") from exc
    output = proc.stdout if stdout is None else proc.stderr
    assert output is not None

    async def stream() -> int:
        async for raw in output:
            job.log(said(raw.decode(errors="replace").rstrip("\n")))
        return await proc.wait()

    try:
        returncode = await asyncio.wait_for(stream(), timeout)
    except asyncio.TimeoutError:
        await _terminate(proc)
        raise JobFailed(f"{_program(cmd)} did not finish within {timeout:.0f} s")
    except asyncio.CancelledError:
        # the job was stopped: so is its program
        job.log(f"--- stopping {_program(cmd)} (pid {proc.pid})")
        await _terminate(proc)
        raise
    if check and returncode:
        raise JobFailed(f"{_program(cmd)} exited with code {returncode}")
    return returncode


async def capture(
    cmd: list[str], cwd: Path | None = None, timeout: float | None = None,
    env: dict | None = None, input: bytes | None = None,
) -> tuple[int, str]:
    """Run a command quietly and return (exit code, stripped output); input
    is its standard input (none: nothing to read)."""
    cwd = _cwd(cmd, cwd)
    try:
        proc = await asyncio.create_subprocess_exec(
            *[str(c) for c in cmd],
            cwd=cwd,
            env=env or _ENV,
            stdin=asyncio.subprocess.DEVNULL if input is None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        return 127, str(exc)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(input), timeout)
    except asyncio.TimeoutError:
        await _terminate(proc)
        return 124, f"no answer within {timeout:.0f} s"
    except asyncio.CancelledError:
        await _terminate(proc)
        raise
    return proc.returncode, out.decode(errors="replace").strip()


async def git(repo: Repository, *args: str) -> str:
    code, out = await capture(repo.git(*args), cwd=repo.path)
    if code:
        raise JobFailed(f"[{repo.name}] git {' '.join(args)} failed: {out}")
    return out


async def remote_branches(path: Path, remote: str, timeout: float = 30, git_options: tuple = ()) -> dict:
    """The branches a working copy's remote has (the ones a pull can follow)
    and the branch checked out; when the remote cannot be reached, the
    remote-tracking branches of the last fetch, with a note."""
    if not path.is_dir():
        return {"error": f"{path} does not exist"}
    code, current = await capture(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path)
    if code:
        return {"error": current.splitlines()[0] if current else "not a git repository"}
    code, out = await capture([*git_command(git_options), "ls-remote", "--heads", remote], cwd=path, timeout=timeout)
    if code == 0:
        branches = [line.split("refs/heads/", 1)[1] for line in out.splitlines() if "refs/heads/" in line]
        return {"branches": sorted(branches), "current": current, "note": None}
    reason = out.splitlines()[-1] if out else f"exit code {code}"
    code, out = await capture(
        ["git", "for-each-ref", "--format=%(refname:strip=3)", f"refs/remotes/{remote}"], cwd=path)
    if code:
        return {"error": f"remote {remote} not reachable: {reason}"}
    branches = [b for b in out.splitlines() if b and b != "HEAD"]
    return {"branches": sorted(branches), "current": current,
            "note": f"remote {remote} not reachable ({reason}): branches of the last fetch"}


async def repository_status(repo: Repository) -> dict:
    """Branch and last commit of a working copy, for the dashboard."""
    if not repo.path.is_dir():
        return {"error": f"{repo.path} does not exist"}
    code, out = await capture(
        ["git", "log", "-1", "--format=%h%x00%cd%x00%s", "--date=format:%d/%m/%Y %H:%M"],
        cwd=repo.path,
    )
    if code:
        return {"error": out}
    sha, date, subject = (out.split("\0") + ["", ""])[:3]
    _, branch = await capture(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo.path)
    return {"sha": sha, "date": date, "subject": subject, "branch": branch}


async def ensure_ready(job: Job, repo: Repository, keep_changes: bool = False) -> None:
    """Fail unless the working copy is on its branch with no local changes
    (keep_changes: local changes are kept, git pull --ff-only refuses to
    overwrite them)."""
    branch = await git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != repo.branch:
        raise JobFailed(
            f"[{repo.name}] {repo.path} is on branch '{branch}', expected '{repo.branch}'"
        )
    changes = await git(repo, "status", "--porcelain", "--untracked-files=no")
    if changes:
        job.log(changes)
        if keep_changes:
            job.log(f"[{repo.name}] uncommitted changes kept (test instance without auto update)")
            return
        raise JobFailed(f"[{repo.name}] {repo.path} has uncommitted changes")


async def update_submodules(job: Job, repo: Repository, check: bool = True) -> None:
    """Check out the submodules at the commits the repository records: a pull,
    a merge or a reset moves only their pointers, and a submodule left behind
    counts as an uncommitted change. Local changes in a submodule make git
    refuse, and they are kept."""
    if not (repo.path / ".gitmodules").is_file():
        return
    first = len(job.lines)
    try:
        await run(job, repo.git("submodule", "update", "--init", "--recursive"),
                  cwd=repo.path, check=check)
    except JobFailed as exc:
        hint = fenced_failure(repo, job.lines[first:])
        if hint is not None:
            raise JobFailed(hint) from exc
        raise JobFailed(f"[{repo.name}] {exc}: its submodules are not on the commits "
                        "it records") from exc


# what a fenced git command (a workspace's repository, config.GIT_FENCE) answers when it needed credentials it no
# longer gets: the machine's, which a workspace's repository never uses (Carlo, 02/12/2026: «chiudi per tutti»)
_NO_CREDENTIALS = ("could not read Username", "could not read Password", "Authentication failed",
                   "returned error: 401", "returned error: 403", "Permission denied (publickey)",
                   "Could not read from remote repository", "Repository not found", "transport 'ssh' not allowed")


LOCAL_FETCH = ("-c", "protocol.file.allow=always", "fetch", "--no-recurse-submodules")
"""A fetch from a folder named on the command (a staging's from its production's clone): the only local path a
fenced git command reads (config.GIT_FENCE), its submodules not fetched from where their own addresses say."""


def fenced_failure(repo: Repository, lines: list[str], said: str | None = None) -> str | None:
    """The words of a fenced git command of repo that failed for want of credentials (lines: its output; said: what
    git_failure made of it): the reason first, then where the workspace's own credentials go; None for any other
    failure, or a repository that is not fenced. It may be the machine's credentials it used, or another cause
    (a wrong address): the reason says which."""
    if not (repo.fenced or tuple(repo.git_options[:len(GIT_FENCE)]) == GIT_FENCE):
        return None
    signs = [re.sub(r"^\d\d:\d\d:\d\d\s+", "", line).strip() for line in lines
             if any(sign in line for sign in _NO_CREDENTIALS)]
    if not signs:
        return None
    return (f"{said or signs[-1]} — this repository used the machine's credentials: save the workspace's git "
            f"credentials (the workspace's page › External services › Git credentials) ({repo.name})")


# the choice of the package among the repositories (a repository named so would be taken for it)
PACKAGE_CHOICE = ":package"


# a job's notes: the instances whose code it works on (deploys.py keeps such a job that failed before moving a
# commit: the strip of the environment says it, UX-015 D4)
CODE_NOTE = "code"


def mark_code(job: Job, instance: Instance) -> None:
    """The job works on the code of instance: a pull, an update, a deploy gone back to."""
    marked = job.notes.setdefault(CODE_NOTE, [])
    if instance.key not in marked:
        marked.append(instance.key)


def git_failure(url: str, lines: list[str]) -> str | None:
    """What a git command that could not reach a repository means here, in
    words (its output: lines), or None when it said something else. GitHub
    answers «Repository not found» to a key it knows that does not read
    that repository (a deploy key of another one), and «Write access to
    repository not granted» (403) to a clone with a token that cannot read
    it: neither says what to do (ber, 23/11/2026)."""
    text = "\n".join(lines)
    host = (re.match(r"(?:https://|ssh://git@|git@)([^/:]+)", url) or [None, "the git server"])[1]
    # an ssh remote a token's host rewrites goes over https: what git reached is in its output
    if url.startswith(("git@", "ssh://")) and "unable to access 'https://" not in text:
        if ("Repository not found" in text or "Permission denied (publickey)" in text
                or "Could not read from remote repository" in text or "does not appear to be a git repository" in text):
            return (f"{url}: {host} did not let OmniaCLI's keys read this repository. Over ssh it is read with the "
                    "repository's own deploy key (+ Add a repository › its key, pasted in the repository's Settings › "
                    "Deploy keys) or with the account key of its workspace (+ Add a repository › The account key of "
                    "workspace …) added to an account that reads it; a key that is "
                    "already the deploy key of another repository is not accepted by GitHub for this one. Or add "
                    "it over https with a token that reads it")
        return None
    if "Write access to repository not granted" in text or "returned error: 403" in text:
        return (f"{url}: the token of {host} in the git credentials cannot read this repository ({host} answered "
                "403). On GitHub: give the token Contents: Read on this repository (Settings › Developer settings › "
                "Personal access tokens › the token › Repository access), or have the organisation approve the "
                "token; or add the repository over ssh with its deploy key")
    if "Authentication failed" in text or "could not read Username" in text or re.search(r"returned error: 401", text):
        return (f"{url}: {host} refused the credentials: no token for {host} in the git credentials of the "
                "workspace, or the token is wrong or expired")
    if "Repository not found" in text or re.search(r"repository '[^']*' not found|returned error: 404", text):
        return (f"{url}: {host} says there is no such repository for these credentials: the address is wrong, or "
                "the token does not reach it (a private repository looks absent to whoever cannot read it)")
    return None


async def pull(job: Job, instance: Instance, only: set[str] | None = None) -> bool:
    """Fast-forward every repository of the instance and its submodules,
    then install its package if a new one is published (packages.py).
    only: the names of the repositories to pull (PACKAGE_CHOICE among them:
    the package too); None: all of them and the package.
    Return True if any repository moved or the package was installed."""
    mark_code(job, instance)
    changed = False
    if only is not None:
        skipped = [r.name for r in instance.repositories if r.name not in only]
        if skipped:
            job.log(f"not pulled (not chosen): {', '.join(skipped)}")
    for repo in instance.repositories:
        if only is not None and repo.name not in only:
            continue
        job.log(f"--- [{repo.name}] pull {repo.remote}/{repo.branch}")
        await ensure_ready(job, repo, keep_changes=instance.keeps_local_changes)
        before = await git(repo, "rev-parse", "HEAD")
        first = len(job.lines)
        try:
            await run(job, repo.git("pull", "--ff-only", repo.remote, repo.branch), cwd=repo.path)
        except JobFailed:
            code, url = await capture(["git", "remote", "get-url", repo.remote], cwd=repo.path)
            said = git_failure(url.strip() if code == 0 else "", job.lines[first:])
            # the reason first, then where the workspace's own credentials go
            hint = fenced_failure(repo, job.lines[first:], said)
            if hint is not None:
                raise JobFailed(hint) from None
            if said is None:
                raise
            raise JobFailed(said) from None
        await update_submodules(job, repo)
        after = await git(repo, "rev-parse", "HEAD")
        if before != after:
            changed = True
            job.log(await git(repo, "log", "--oneline", f"{before}..{after}"))
        else:
            job.log(f"[{repo.name}] already up to date")
    if instance.package is not None and (only is None or PACKAGE_CHOICE in only) \
            and await packages.update(job, instance):
        changed = True
    return changed


async def pull_preview(instance: Instance, timeout: float = 60) -> list[dict]:
    """What a pull would bring, for the choice before it: per repository its
    branch and the commits not yet pulled (a fetch, in parallel), or the
    error; then the package, when the instance has one."""
    async def one(repo: Repository) -> dict:
        # checked: when the remote was asked (the Code table's State column says it); first: the subject of
        # the oldest commit not yet pulled, the next one an update brings
        row = {"name": repo.name, "label": repo.name, "branch": repo.branch, "remote": repo.remote,
               "pending": None, "error": None, "first": "",
               "checked": datetime.datetime.now().isoformat(timespec="seconds")}
        if not repo.path.is_dir():
            row["error"] = f"{repo.path} does not exist"
            return row
        code, out = await capture(repo.git("fetch", repo.remote, repo.branch), cwd=repo.path, timeout=timeout)
        if code:
            row["error"] = f"git fetch failed: {out.splitlines()[-1] if out else code}"
            return row
        code, out = await capture(["git", "rev-list", "--count", "HEAD..FETCH_HEAD"], cwd=repo.path)
        if code:
            row["error"] = f"git rev-list failed: {out}"
        else:
            row["pending"] = int(out)
        if row["pending"]:
            code, out = await capture(["git", "log", "--reverse", "--format=%s", "HEAD..FETCH_HEAD"], cwd=repo.path)
            row["first"] = out.splitlines()[0].strip() if code == 0 and out.strip() else ""
        return row

    rows = list(await asyncio.gather(*(one(r) for r in instance.repositories)))
    if instance.package is not None:
        row = {"name": PACKAGE_CHOICE, "label": f"package {instance.package.name}", "pending": None, "error": None}
        try:
            row["pending"] = len(await packages.pending(instance))
        except Exception as exc:  # a download site that cannot be reached: said, not fatal
            row["error"] = str(exc) or type(exc).__name__
        rows.append(row)
    return rows


async def repository_states(instance: Instance, timeout: float = 60) -> list[dict]:
    """Each repository as the Environments tab shows it: its branch, the
    commit checked out (and its subject), the commits not yet pulled (a
    fetch, in parallel) and the last one of its branch there, its remote's
    address; or the error."""
    async def one(repo: Repository) -> dict:
        row = {"name": repo.name, "branch": repo.branch, "commit": None, "subject": "", "pending": None,
               "new": None, "url": "", "error": None}
        if not repo.path.is_dir():
            row["error"] = f"{repo.path} does not exist"
            return row
        code, out = await capture(["git", "log", "-1", "--format=%H%n%s"], cwd=repo.path)
        if code:
            row["error"] = f"git log failed: {out[-200:]}"
            return row
        row["commit"], _, row["subject"] = out.partition("\n")
        code, out = await capture(repo.git("remote", "get-url", repo.remote), cwd=repo.path)
        row["url"] = out.strip() if code == 0 else ""
        code, out = await capture(repo.git("fetch", repo.remote, repo.branch), cwd=repo.path, timeout=timeout)
        if code:
            row["error"] = f"git fetch failed: {out.splitlines()[-1] if out else code}"
            return row
        code, out = await capture(["git", "rev-list", "--count", "HEAD..FETCH_HEAD"], cwd=repo.path)
        if code == 0:
            row["pending"] = int(out)
        code, out = await capture(["git", "rev-parse", "FETCH_HEAD"], cwd=repo.path)
        row["new"] = out.strip() if code == 0 else None
        return row

    return list(await asyncio.gather(*(one(r) for r in instance.repositories)))


async def pending_updates(instance: Instance) -> dict[str, int]:
    """Fetch every repository; return {repository: commits not yet pulled},
    and {"package <name>": 1} when a new package is published."""
    pending = {}
    for repo in instance.repositories:
        code, out = await capture(repo.git("fetch", repo.remote, repo.branch), cwd=repo.path)
        if code:
            raise JobFailed(f"[{repo.name}] git fetch failed: {out}")
        code, out = await capture(["git", "rev-list", "--count", "HEAD..FETCH_HEAD"], cwd=repo.path)
        if code:
            raise JobFailed(f"[{repo.name}] git rev-list failed: {out}")
        if int(out):
            pending[repo.name] = int(out)
    pending.update(await packages.pending(instance))
    return pending


async def restart(job: Job, instance: Instance) -> None:
    await instance.plugin.before_start(instance)
    if instance.restart.type == "process":
        await restart_process(job, instance)
        return
    if instance.restart.type == "compose":
        # the helper runs up -d first: a changed .env or image needs its
        # containers made again, which a restart does not do
        job.log(f"--- restart compose project {instance.restart.service}")
        await run(job, instance.restart.command("restart"), timeout=RESTART_TIMEOUT)
        return
    job.log(f"--- restart {instance.restart.type} service {instance.restart.service}")
    await run(job, instance.restart.command(), timeout=RESTART_TIMEOUT)


async def service_state(instance: Instance) -> str | None:
    """ActiveState of a systemd instance's unit (active, inactive, failed,
    activating...), or the state of a compose project (compose_state); None
    when it is neither or the unit is not found."""
    if instance.restart.type == "compose":
        code, out = await capture(instance.restart.command("state"))
        return None if code else compose_state(out)
    if instance.restart.type != "systemd":
        return None
    code, out = await capture(["systemctl", "show", "-p", "LoadState", "-p", "ActiveState",
                               instance.restart.service])
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if code or props.get("LoadState") != "loaded":
        return None
    return props.get("ActiveState") or None


def compose_containers(ps_json: str) -> list[dict] | None:
    """The containers of docker compose ps -a --format json (one object per
    line; an array before Compose 2.21), among the warnings docker compose
    may write with it; None when it cannot be read."""
    containers = []
    try:
        for line in ps_json.splitlines():
            line = line.strip()
            if line.startswith("["):
                containers += json.loads(line)
            elif line.startswith("{"):
                containers.append(json.loads(line))
    except ValueError:
        return None
    return containers if all(isinstance(c, dict) for c in containers) else None


def compose_state(ps_json: str) -> str | None:
    """From docker compose ps -a --format json (compose_containers): active
    when every container runs, inactive when none does or there is none,
    partial otherwise; None when it cannot be read."""
    containers = compose_containers(ps_json)
    if containers is None:
        return None
    running = [c.get("State") == "running" for c in containers]
    if running and all(running):
        return "active"
    return "partial" if any(running) else "inactive"


class LogUnavailable(Exception):
    """The log of a compose instance cannot be read: the message says why."""


# a line of docker compose logs --timestamps: its UTC time, then the line
_LOG_LINE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?Z ?(.*)")
# a terminal's escapes docker compose may put before a line (ESC[2K)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
LOG_TIMEOUT = 60


def _micros(date: str, fraction: str | None) -> int:
    """Microseconds since the epoch: a JavaScript number keeps them exact
    (nanoseconds would not fit in its 53 bits)."""
    seconds = datetime.datetime.strptime(date, "%Y-%m-%dT%H:%M:%S").replace(
        tzinfo=datetime.timezone.utc).timestamp()
    return int(seconds) * 1_000_000 + int((fraction or "").ljust(6, "0")[:6])


def _since(micros: int) -> str:
    moment = datetime.datetime.fromtimestamp(micros // 1_000_000, datetime.timezone.utc)
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{micros % 1_000_000:06d}Z"


async def compose_log(instance: Instance, pos: int | None = None, initial: int = 300) -> dict:
    """The log of a compose instance, as logtail.read_since gives a file's:
    the last `initial` lines when pos is None, else those written after pos
    (the time of the last line read, in microseconds). docker compose logs
    gives them through the helper; a container made again starts a new
    log, read on from the same time."""
    service = instance.plugin.log_service(instance)
    if not service:
        raise LogUnavailable(f"{instance.plugin.label} names no service whose output is its log")
    args = ["--tail", str(initial)] if pos is None else ["--since", _since(pos)]
    code, out = await capture(instance.restart.command("logs", service, *args), timeout=LOG_TIMEOUT)
    if code:
        raise LogUnavailable(out.splitlines()[-1] if out else f"docker compose logs ended with {code}")
    lines, last, first_moment = [], pos, None
    for raw in out.splitlines():
        found = _LOG_LINE.match(_ANSI.sub("", raw))
        if not found:
            continue  # a warning of docker compose, not a line of the log
        moment = _micros(found.group(1), found.group(2))
        # --since includes the line at that time, already given
        if pos is not None and moment <= pos:
            continue
        lines.append(found.group(3))
        first_moment = first_moment or found.group(1) + "Z"
        last = moment if last is None else max(last, moment)
    if last is None:
        # nothing yet: what is written from now on
        last = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1_000_000)
    return {"lines": lines, "pos": last, "inode": 0, "rotated": False, "more": False,
            "first": first_moment}


# the helper's last line after a cut span: the lines of the span, those given
_LOG_CUT = re.compile(r"#omniacli-logs total=(\d+|more) kept=(\d+)")


async def compose_span(instance: Instance, since: datetime.datetime, until: datetime.datetime,
                       keep: str = "last", cap: int = 10000) -> dict:
    """The log of a compose instance from since to until, as
    logtail.read_span gives a file's: {lines, total, truncated, first, last}
    (first and last: the UTC times of the first and last line, ISO).
    total is None when the first cap lines were kept and the rest not read."""
    service = instance.plugin.log_service(instance)
    if not service:
        raise LogUnavailable(f"{instance.plugin.label} names no service whose output is its log")
    stamp = lambda moment: _since(int(moment.timestamp()) * 1_000_000)  # noqa: E731
    args = ["--since", stamp(since), "--until", stamp(until), f"--{keep}", str(cap)]
    code, out = await capture(instance.restart.command("logs", service, *args), timeout=LOG_TIMEOUT)
    if code:
        raise LogUnavailable(out.splitlines()[-1] if out else f"docker compose logs ended with {code}")
    lines, moments, total = [], [], None
    for raw in out.splitlines():
        cut = _LOG_CUT.fullmatch(raw.strip())
        if cut:
            total = None if cut.group(1) == "more" else int(cut.group(1))
            continue
        found = _LOG_LINE.match(_ANSI.sub("", raw))
        if found:
            lines.append(found.group(3))
            moments.append(found.group(1) + "Z")
    return {"lines": lines, "total": total, "truncated": total is None or total > len(lines),
            "first": moments[0] if moments else None, "last": moments[-1] if moments else None}


def _service(instance: Instance) -> str:
    kind = "compose project" if instance.restart.type == "compose" else "systemd service"
    return f"{kind} {instance.restart.service}"


def _label(instance: Instance) -> str:
    return instance.plugin.label


def _config(instance: Instance) -> Path | None:
    """The config file the instance's processes are started with (plugin)."""
    return instance.plugin.process_config(instance)


async def start(job: Job, instance: Instance) -> None:
    """Start the systemd service or the compose project, or the process
    OmniaCLI starts itself."""
    await instance.plugin.before_start(instance)
    if instance.restart.type == "process":
        job.log(f"--- start {_label(instance)} started by OmniaCLI ({_config(instance)})")
        if managed_pid(instance) is not None:
            job.log("already running")
            return
        await restart_process(job, instance)
        return
    if instance.restart.type not in ("systemd", "compose"):
        raise JobFailed(f"Start is for a systemd service, a compose project or an {_label(instance)} "
                        "OmniaCLI starts itself")
    job.log(f"--- start {_service(instance)}")
    await run(job, instance.restart.command("start"), timeout=RESTART_TIMEOUT)


# The processes OmniaCLI started, to reap them when they end; one started
# before OmniaCLI was restarted is found again from its pid file.
_children: dict[str, subprocess.Popen] = {}


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def _pgid(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def _config_pids(instance: Instance) -> list[int]:
    from .metrics import processes_by_config  # metrics imports ops

    config = _config(instance)
    return processes_by_config().get(os.path.realpath(config), []) if config is not None else []


def managed_pid(instance: Instance) -> int | None:
    """The process OmniaCLI started for the instance, if it still runs."""
    child = _children.get(instance.key)
    if child is not None and child.poll() is not None:
        _children.pop(instance.key, None)
    try:
        pid = int(instance.pid_file.read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_text().split("\0")
    except OSError:
        return None
    # the pid may have been given to another program since
    config = _config(instance)
    if not _alive(pid) or config is None or str(config) not in argv:
        return None
    return pid


def foreign_pids(instance: Instance, own: int | None) -> list[int]:
    """Processes started with the instance's config that OmniaCLI did not
    start: its own run in the process group it created."""
    return [p for p in _config_pids(instance) if own is None or _pgid(p) != own]


def _process_facts(pid: int) -> dict:
    """What /proc tells of a process: its user, when it started and what
    started it (None where it cannot be read)."""
    facts = {"pid": pid, "user": None, "since": None, "parent": None, "detached": False}
    try:
        import pwd

        facts["user"] = pwd.getpwuid(os.stat(f"/proc/{pid}").st_uid).pw_name
    except (OSError, KeyError, ImportError):
        pass
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        ppid, ticks = int(fields[1]), int(fields[19])
        boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
        facts["since"] = datetime.datetime.fromtimestamp(boot + ticks / os.sysconf("SC_CLK_TCK"))
        if ppid == 1:
            facts["detached"] = True
        else:
            parent = Path(f"/proc/{ppid}/comm").read_text().strip()
            # a user's systemd takes the processes whose starter ended
            facts["detached"] = parent == "systemd"
            facts["parent"] = None if facts["detached"] else f"{parent} (pid {ppid})"
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    return facts


def foreign_problem(instance: Instance, pids: list[int]) -> str:
    """Why OmniaCLI does not start the instance while processes it did not
    start run with its config, which they are, and what to do to go on."""
    described = []
    users = set()
    for pid in pids:
        f = _process_facts(pid)
        parts = []
        if f["user"]:
            parts.append(f"user {f['user']}")
            users.add(f["user"])
        if f["since"]:
            parts.append(f"since {f['since']:%Y-%m-%d %H:%M}")
        if f["detached"]:
            parts.append("left running after what started it ended (nohup, setsid or a closed terminal)")
        elif f["parent"]:
            parts.append(f"started by {f['parent']}")
        described.append(", ".join([f"pid {pid}", *parts]))
    kill = f"kill {' '.join(map(str, pids))}"
    who = f" as {' or '.join(sorted(users))}" if users else ""
    return (f"{_label(instance)} is already running with {_config(instance)}, but OmniaCLI did not start "
            f"it: {'; '.join(described)}. OmniaCLI starts one {_label(instance)} per config and never stops "
            f"one it did not start. To go on: stop it where it was started (its terminal, the Stop button "
            f"of the IDE) or with \"{kill}\"{who}, then Restart: OmniaCLI starts its own")


async def stop_process(job: Job, instance: Instance, pid: int) -> None:
    """SIGTERM to the process group (Odoo and its workers), SIGKILL after
    STOP_TIMEOUT seconds."""
    job.log(f"stopping {_label(instance)}, pid {pid}")
    for sig, wait in ((signal.SIGTERM, STOP_TIMEOUT), (signal.SIGKILL, 10)):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            break
        for _ in range(wait * 2):
            if not any(_alive(p) for p in _config_pids(instance) if _pgid(p) == pid):
                break
            await asyncio.sleep(0.5)
        else:
            job.log(f"still running after {wait} s" + (", sending SIGKILL" if sig == signal.SIGTERM else ""))
            continue
        break
    else:
        raise JobFailed(f"{_label(instance)}, pid {pid}, does not stop")
    instance.pid_file.unlink(missing_ok=True)
    child = _children.pop(instance.key, None)
    if child is not None:
        child.poll()  # reaps it
    job.log("stopped")


async def start_process(job: Job, instance: Instance) -> int:
    """Start the plugin's command in its own session, so that it outlives
    OmniaCLI, with its output appended to the instance's log."""
    cmd, cwd = instance.plugin.process_command(instance)
    cmd = [str(c) for c in cmd]
    job.log(f"$ {shlex.join(cmd)}   (output to {instance.log_file})")
    instance.log_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(instance.log_file, "ab") as out:
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            out.write(f"--- {stamp} started by OmniaCLI: {shlex.join(cmd)}\n".encode())
            out.flush()
            child = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, env=_ENV,
                                     stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        raise JobFailed(f"cannot start {_label(instance)}: {exc}") from exc
    _children[instance.key] = child
    instance.pid_file.write_text(f"{child.pid}\n")
    for _ in range(START_WAIT * 2):
        await asyncio.sleep(0.5)
        if child.poll() is not None:
            instance.pid_file.unlink(missing_ok=True)
            _children.pop(instance.key, None)
            raise JobFailed(f"{_label(instance)} exited with code {child.returncode} at once: see its log "
                            f"{instance.log_file}")
    job.log(f"{_label(instance)} started, pid {child.pid}")
    return child.pid


async def stop(job: Job, instance: Instance) -> None:
    """Stop the systemd service or the compose project, or the process
    OmniaCLI started (one it did not start is not touched); an init.d
    service is not stopped from here."""
    if instance.restart.type in ("systemd", "compose"):
        job.log(f"--- stop {_service(instance)}")
        await run(job, instance.restart.command("stop"), timeout=RESTART_TIMEOUT)
        return
    if instance.restart.type != "process":
        raise JobFailed(f"Stop is for a systemd service, a compose project or an {_label(instance)} "
                        "OmniaCLI starts itself")
    job.log(f"--- stop {_label(instance)} started by OmniaCLI ({_config(instance)})")
    own = managed_pid(instance)
    if own is None:
        others = foreign_pids(instance, None)
        job.log("not running as OmniaCLI's" + (f", not touched. {foreign_problem(instance, others)}"
                                                if others else ""))
        return
    await stop_process(job, instance, own)


async def restart_process(job: Job, instance: Instance) -> None:
    job.log(f"--- restart {_label(instance)} started by OmniaCLI ({_config(instance)})")
    own = managed_pid(instance)
    others = foreign_pids(instance, own)
    if others:
        raise JobFailed(foreign_problem(instance, others))
    if own is not None:
        await stop_process(job, instance, own)
    await start_process(job, instance)


async def backup(job: Job, instance: Instance, backup_dir: Path, options: dict | None = None) -> Path:
    """The plugin's backup, into <backup_dir>/<server>/<role>; options: the
    values of its backup_fields (none: its defaults)."""
    return await backup_into(job, instance, backup_dir / instance.server / instance.role, options)


async def backup_into(job: Job, instance: Instance, dest_dir: Path, options: dict | None = None) -> Path:
    """The plugin's backup into dest_dir, the instance's backup folder. A
    checklist the caller does not give (None) while its checkbox is ticked
    takes the ticks of the instance's last backup dialog (backupchoices),
    when it chose one; without, the plugin's own default. The folder is
    700 and the zip 600, whatever the plugin made (private.py)."""
    if not instance.plugin.has_backup:
        raise JobFailed(f"{_label(instance)} has no backup")
    private.backup_folder(dest_dir)
    options = dict(options or {})
    remembered = backupchoices.load(dest_dir)
    fields = instance.plugin.backup_fields()
    for f in fields:
        if f.kind != "checklist" or options.get(f.key) is not None:
            continue
        if f.shown_with and not options.get(f.shown_with):
            continue
        if not isinstance((remembered.get("values") or {}).get(f.key), list):
            continue
        threshold = next((g for g in fields if g.key == f.threshold), None)
        megabytes = (remembered["values"].get(f.threshold) if threshold else None)
        if megabytes in (None, "") and threshold is not None:
            megabytes = threshold.default
        rows = (await instance.plugin.backup_choices(instance, f.key))["rows"]
        options[f.key] = backupchoices.ticked(rows, remembered, f.key, megabytes)
        job.log(f"--- {f.label}: the choice of the backup dialog of {remembered.get('saved', '?')} "
                f"({remembered.get('user') or '?'}): {', '.join(options[f.key]) or 'none'}")
    made = private.backup_file(await instance.plugin.backup(job, instance, dest_dir, options))
    # its SHA-256, to tell later whether the file is still the one made now
    await backupcheck.record(made)
    return made


# the backups made before an update: their names start so, the last few kept
PRE_UPDATE_PREFIX = "pre-update_"
KEEP_PRE_UPDATE = 3


async def backup_before_update(job: Job, instance: Instance, folder: Path | None,
                               always: bool = False) -> Path | None:
    """When the instance asks for it (always: whether it asks or not, a
    deploy gone back to), its backup into folder (the choices of its last
    backup dialog) named as one made before an update; the older ones
    beyond KEEP_PRE_UPDATE deleted. None when it makes none. Its name is in
    job.notes["backups"]: the deploys' history names it (deploys.py)."""
    if not (instance.backup_before_update or always) or folder is None or not instance.plugin.has_backup:
        return None
    job.log("--- backup before the update")
    made = await backup_into(job, instance, folder)
    dest = made.with_name(PRE_UPDATE_PREFIX + made.name)
    os.replace(made, dest)
    backupcheck.rename(folder, made.name, dest.name)
    job.log(f"Backup {dest.name} ({dest.stat().st_size} bytes)")
    notes = getattr(job, "notes", None)
    if isinstance(notes, dict):
        notes.setdefault("backups", {})[getattr(instance, "key", "")] = dest.name
    found = sorted((p for p in folder.glob(f"{PRE_UPDATE_PREFIX}*.zip") if p.is_file()),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    for old in found[KEEP_PRE_UPDATE:]:
        job.log(f"--- delete {old.name} (the last {KEEP_PRE_UPDATE} backups before an update are kept)")
        old.unlink(missing_ok=True)
    return dest


async def pull_restart(job: Job, instance: Instance, only_if_changed: bool = False,
                       only: set[str] | None = None, backup_folder: Path | None = None) -> None:
    """Pull, do what follows a pull (Odoo: update the changed modules) and
    restart; backup_folder: where the backup before the update goes, made
    only when the pull brings something (none: no backup). An instance
    switched to the update without stopping (zerodowntime.py), running:
    that one, or the normal one with why not."""
    mark_code(job, instance)
    found = zerodowntime.choice(instance)
    if found is not None and not await _stopped(instance):
        await zerodowntime.pull_restart(
            job, instance, found, only, only_if_changed, backup_folder,
            lambda: _pull_restart(job, instance, only_if_changed, only, backup_folder))
        return
    await _pull_restart(job, instance, only_if_changed, only, backup_folder)


async def _pull_restart(job: Job, instance: Instance, only_if_changed: bool, only: set[str] | None,
                        backup_folder: Path | None) -> None:
    backup_first = backup_folder is not None and instance.backup_before_update and instance.plugin.has_backup
    # a compose project's Odoo is stopped before its code moves (stop_serving): only when the fetch, while it
    # serves, says something moves
    moving = None
    if backup_first or instance.restart.type == "compose":
        rows = await pull_preview(instance)
        moving = any((row["pending"] or 0) > 0 for row in rows if only is None or row["name"] in only)
        if backup_first and moving:
            await backup_before_update(job, instance, backup_folder)
        if only_if_changed and not moving and not any(row.get("error") for row in rows):
            # the auto update: the fetch said it, no second one
            job.log("Nothing new to deploy")
            return
    was_stopped = await _stopped(instance)
    stopped = moving is not False and not was_stopped and await instance.plugin.stop_serving(job, instance)
    try:
        changed = await pull(job, instance, only)
        if only_if_changed and not changed:
            job.log("Nothing new to deploy")
            if stopped:
                await serve_again(job, instance)
            return
        if changed and not stopped and not was_stopped and moving is False:
            # a commit pushed between the fetch and the pull: stopped now, before its modules are updated
            stopped = await instance.plugin.stop_serving(job, instance)
        await instance.plugin.after_pull(job, instance)
    except BaseException:
        if stopped:
            await start_again(job, instance)
        raise
    if only_if_changed and was_stopped:
        # the auto update: a service someone stopped stays stopped
        job.log(f"{_label(instance)} is stopped: not started again")
        return
    await (serve_again if stopped else restart)(job, instance)


async def serve_again(job: Job, instance: Instance) -> None:
    """An instance an update stopped (stop_serving) started, then its users
    given back to it (start_serving: the maintenance page taken away once it
    answers)."""
    await start(job, instance)
    await instance.plugin.start_serving(job, instance)


async def start_again(job: Job, instance: Instance) -> None:
    """An instance an update stopped (stop_serving) started again after the
    update failed, on the code it has now: not left stopped for its users."""
    job.log(f"--- the update failed: {_label(instance)} is started again, on the code it has now")
    try:
        await start(job, instance)
    except JobFailed as exc:
        job.log(f"{_label(instance)} did not start again: {exc}")
        # it will not answer: what said it is stopped for an update goes now
        await instance.plugin.start_serving(job, instance, wait=False)
        return
    await instance.plugin.start_serving(job, instance)


async def while_stopped(job: Job, instance: Instance, change: Callable[[], Awaitable[None]]) -> None:
    """change() (the code moved, what follows a pull) with what serves the
    instance stopped first when its plugin says so (stop_serving), then
    started; otherwise change() and a restart. A failure starts it again."""
    stopped = not await _stopped(instance) and await instance.plugin.stop_serving(job, instance)
    try:
        await change()
    except BaseException:
        if stopped:
            await start_again(job, instance)
        raise
    await (serve_again if stopped else restart)(job, instance)


async def _stopped(instance: Instance) -> bool:
    if instance.restart.type == "process":
        return managed_pid(instance) is None
    return await service_state(instance) in ("inactive", "failed")


async def merge_to_production(job: Job, server: Server, backup_dir: Path) -> None:
    """Back up production, merge into it the commits deployed on test, push,
    do what follows a pull (Odoo: update the changed modules) and restart
    production. A type without a backup is merged without one.

    What is merged is the commit checked out on the test server, not the tip
    of its remote branch: production gets exactly what was tested.
    """
    prod, test = server.production, server.test
    if prod is None or test is None:
        raise JobFailed(f"server {server.name} needs both a production and a test instance")
    # a test or develop server may have a repository its production has not (docs/environments.md)
    missing = [r.name for r in test.repositories if prod.repository(r.name) is None]
    if missing:
        raise JobFailed(f"{prod.key} has no repository {', '.join(missing)}: add it to production first, "
                        "then merge")

    if prod.plugin.has_backup:
        await backup(job, prod, backup_dir)
    else:
        job.log(f"--- no backup: {_label(prod)} has none")

    merged: list[tuple[Repository, str]] = []  # (production repository, HEAD before)
    try:
        for test_repo in test.repositories:
            repo = prod.repository(test_repo.name)
            job.log(f"--- [{repo.name}] merge test into {repo.branch}")
            await ensure_ready(job, repo)
            # what runs on test must be a commit, or production would get
            # something else than what was tested
            if await git(test_repo, "status", "--porcelain", "--untracked-files=no"):
                raise JobFailed(f"[{test_repo.name}] the test copy {test_repo.path} has uncommitted "
                                "changes: commit and push them, or discard them, before the merge")
            tested = await git(test_repo, "rev-parse", "HEAD")
            before = await git(repo, "rev-parse", "HEAD")
            merged.append((repo, before))
            await run(job, repo.git("pull", "--ff-only", repo.remote, repo.branch), cwd=repo.path)
            await run(job, repo.git("fetch", repo.remote), cwd=repo.path)
            code, _ = await capture(["git", "cat-file", "-e", f"{tested}^{{commit}}"], cwd=repo.path)
            if code:
                raise JobFailed(
                    f"[{repo.name}] the tested commit {tested[:10]} is not on "
                    f"{repo.remote}: push the test branch first"
                )
            code = await run(
                job,
                [
                    "git",
                    "merge",
                    "--no-edit",
                    "-m",
                    f"Merge tested {test_repo.branch} ({tested[:10]}) into {repo.branch} [OmniaCLI]",
                    tested,
                ],
                cwd=repo.path,
                check=False,
            )
            if code:
                await run(job, ["git", "merge", "--abort"], cwd=repo.path, check=False)
                raise JobFailed(
                    f"[{repo.name}] merge conflict: resolve it by hand, nothing was pushed"
                )
            await update_submodules(job, repo)
    except JobFailed:
        for repo, before in reversed(merged):
            job.log(f"--- [{repo.name}] roll back to {before[:10]}")
            # the working copy was clean (ensure_ready), so nothing local is lost
            await run(job, ["git", "reset", "--hard", before], cwd=repo.path, check=False)
            await update_submodules(job, repo, check=False)
        raise

    pushed = []
    for repo, _ in merged:
        job.log(f"--- [{repo.name}] push {repo.branch}")
        try:
            await run(job, repo.git("push", repo.remote, f"HEAD:{repo.branch}"), cwd=repo.path)
        except JobFailed as exc:
            raise JobFailed(
                f"{exc}; already pushed: {', '.join(pushed) or 'none'}. "
                "Production was merged locally but not restarted"
            ) from exc
        pushed.append(repo.name)

    await prod.plugin.after_pull(job, prod)
    await restart(job, prod)
