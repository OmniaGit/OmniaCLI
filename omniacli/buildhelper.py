# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The helper of the Linux build containers (containertype.py).

    omniacli build-helper image <tag> [<folder with a Dockerfile>]
    omniacli build-helper has-image <tag>
    omniacli build-helper run <name> <image> <cpus> <memory> <builds folder> <local folder> <env file>
                              -- <program> [arguments]
    omniacli build-helper kill <name>

Whoever may run docker is root on the machine (composehelper.py), so on a
server the service's user reaches docker only through this helper, with
sudo (OMNIACLI_BUILD_CONTAINERS=1 in /etc/default/omniacli); where the user
may use docker itself (a member of the group docker) OmniaCLI runs it
without sudo.

It takes a fixed set of actions with checked arguments, never a docker
command of the caller's. A command runs in a container that is the caller
and no more: as the caller's user and group (SUDO_UID, SUDO_GID; the
helper's own without sudo), with every capability dropped, no new
privileges, never --privileged, and only two folders of the caller's own
mounted, the builds' folder on /builds and the local one on /local (a
folder the caller does not own, or a symbolic link, is refused). The image
may be any: run as the caller without capabilities it cannot become more.
A TERM or an INT (the job stopped, its timeout) kills the container, which
docker run alone would leave running."""

from __future__ import annotations

import os
import re
import signal
import stat
import subprocess
import sys
from pathlib import Path

DOCKER = "docker"
# an image's reference: [registry[:port]/]path[:tag][@digest], no option
IMAGE = re.compile(r"[a-z0-9][a-z0-9._/:-]{0,199}(@sha256:[a-f0-9]{64})?")
# the name of a container of a command
NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,99}")
CPUS = re.compile(r"\d{1,3}(\.\d{1,2})?")
MEMORY = re.compile(r"\d{1,6}[mg]")
PREFIX = "omniacli-build-"


class Refused(Exception):
    pass


def caller() -> tuple[int, int]:
    """The user and group the containers run as: who called sudo, else this process."""
    if os.geteuid() == 0 and os.environ.get("SUDO_UID", "").isdigit():
        return int(os.environ["SUDO_UID"]), int(os.environ.get("SUDO_GID", "") or os.environ["SUDO_UID"])
    return os.getuid(), os.getgid()


def own_folder(value: str, uid: int) -> str:
    """A folder of the caller's own, by its absolute path, not a link."""
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise Refused(f"{value}: not an absolute path")
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise Refused(f"{value}: not a folder")
    if info.st_uid != uid:
        raise Refused(f"{value}: not a folder of the caller's own")
    return str(path)


def context_folder(value: str, uid: int) -> str:
    """The folder an image is built from: the caller's own, or root's
    where the caller cannot write (the images the package brings): its
    Dockerfile then is root's, so no file of root's gets into an image."""
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise Refused(f"{value}: not an absolute path")
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise Refused(f"{value}: not a folder")
    if info.st_uid == uid:
        return str(path)
    if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise Refused(f"{value}: neither the caller's own nor root's alone")
    dockerfile = path / "Dockerfile"
    found = os.lstat(dockerfile)
    if stat.S_ISLNK(found.st_mode) or found.st_uid != 0 or found.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise Refused(f"{dockerfile}: not root's alone")
    return str(path)


def own_file(value: str, uid: int) -> str:
    path = Path(value)
    if not path.is_absolute():
        raise Refused(f"{value}: not an absolute path")
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
        raise Refused(f"{value}: not a file of the caller's own")
    return str(path)


def checked(pattern: re.Pattern, value: str, what: str) -> str:
    if not pattern.fullmatch(value):
        raise Refused(f"{what} {value!r} is not one")
    return value


def run_argv(name: str, image: str, cpus: str, memory: str, builds: str, local: str, env_file: str,
             command: list[str], uid: int, gid: int) -> list[str]:
    """docker run of one command, as the module's docstring says."""
    return [DOCKER, "run", "--rm", "--init", "--name", PREFIX + name,
            "--user", f"{uid}:{gid}", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--cpus", cpus, "--memory", memory,
            "-v", f"{builds}:/builds", "-v", f"{local}:/local",
            "-e", "HOME=/local/home", "--env-file", env_file, "-w", "/builds",
            image, *command]


def _run(argv: list[str]) -> int:
    """argv, killing its container when this helper is asked to stop."""
    name = argv[argv.index("--name") + 1]
    proc = subprocess.Popen(argv)

    def stop(signum, frame):
        subprocess.run([DOCKER, "kill", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return proc.wait()


def main(args: list[str]) -> int:
    try:
        return _main(args)
    except Refused as exc:
        print(f"build-helper: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"build-helper: {exc.strerror}: {exc.filename}", file=sys.stderr)
        return 2


def _main(args: list[str]) -> int:
    if not args:
        raise Refused("no action: image, has-image, run or kill")
    action, rest = args[0], args[1:]
    uid, gid = caller()
    if action == "has-image" and len(rest) == 1:
        image = checked(IMAGE, rest[0], "image")
        return subprocess.run([DOCKER, "image", "inspect", image], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode and 1
    if action == "image" and len(rest) in (1, 2):
        image = checked(IMAGE, rest[0], "image")
        if len(rest) == 2:
            folder = context_folder(rest[1], uid)
            return subprocess.run([DOCKER, "build", "-t", image, folder]).returncode
        if subprocess.run([DOCKER, "image", "inspect", image], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0:
            print(f"{image} is here")
            return 0
        return subprocess.run([DOCKER, "pull", image]).returncode
    if action == "kill" and len(rest) == 1:
        return subprocess.run([DOCKER, "kill", PREFIX + checked(NAME, rest[0], "name")]).returncode
    if action == "run" and len(rest) >= 9 and rest[7] == "--":
        name, image, cpus, memory, builds, local, env_file = rest[:7]
        argv = run_argv(checked(NAME, name, "name"), checked(IMAGE, image, "image"), checked(CPUS, cpus, "cpus"),
                        checked(MEMORY, memory, "memory"), own_folder(builds, uid), own_folder(local, uid),
                        own_file(env_file, uid), rest[8:], uid, gid)
        return _run(argv)
    raise Refused(f"no action {' '.join(args[:1])!r} with these arguments")
