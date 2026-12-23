# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The virtual machine type container_linux: a Linux of a Docker image,
for the recipes' builds that make Linux files (a .deb, a wheel, a program
for the oldest Debian it must run on).

Its settings: image, the Docker image the commands run in; dockerfile, a
folder of this computer with a Dockerfile it is built from (empty: the
image is pulled); cpus and memory, the most a command takes.

Nothing of it runs between commands: it is "running" when its image is
here, and its start makes the image (docker build of the folder, else
docker pull). Each command is a container of its own, removed at its end,
made by the build helper (buildhelper.py) as OmniaCLI's user, with the
builds' folder on /builds (as a Windows build machine has it on its
letter) and a folder of its own on /local, where a recipe's virtualenv
stays from one command to the next."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import tempfile
from pathlib import Path

from . import ops
from .config import OMNIACLI_COMMAND, ConfigError
from .plugin_api import VM_TYPE_API, Field, Job, JobFailed, VirtualMachine, VmHost, VmState, VmType

DEFAULT_CPUS = "4"
DEFAULT_MEMORY = "8g"
SOCKET = Path("/var/run/docker.sock")
# where the builds' folder (buildsources.share_dir) and the local one are seen
BUILDS, LOCAL = "/builds", "/local"
STATE_TIMEOUT = 30.0
IMAGE_TIMEOUT = 3600.0


def helper(*args: str) -> list[str]:
    """The build helper: itself where OmniaCLI's user may use docker, else through sudo."""
    direct = os.geteuid() == 0 or os.access(SOCKET, os.W_OK)
    return [*(() if direct else ("sudo", "-n")), str(OMNIACLI_COMMAND), "build-helper", *args]


def local_dir(builds_dir: Path) -> Path:
    """The folder a container machine sees on /local."""
    return builds_dir / "local"


class ContainerLinux(VmType):
    name = "container_linux"
    label = "Linux container (Docker)"
    api_version = VM_TYPE_API
    # what a recipe's build finds in it: Linux paths (buildsources.linux_places)
    linux_builds = True

    def available(self) -> str | None:
        return None if shutil.which("docker") else "docker is not on the PATH of OmniaCLI's user"

    def parse_options(self, data: dict, where: str) -> dict:
        from .buildhelper import CPUS, IMAGE, MEMORY

        image = str(data.get("image") or "").strip()
        if not IMAGE.fullmatch(image):
            raise ConfigError(f"{where}: image names no Docker image (debian:11, omniacli-build/debian11)")
        dockerfile = str(data.get("dockerfile") or "").strip()
        if dockerfile and not os.path.isabs(dockerfile):
            raise ConfigError(f"{where}: dockerfile is the full path of a folder with a Dockerfile")
        cpus = str(data.get("cpus") or DEFAULT_CPUS).strip()
        memory = str(data.get("memory") or DEFAULT_MEMORY).strip().lower()
        if not CPUS.fullmatch(cpus) or float(cpus) <= 0:
            raise ConfigError(f"{where}: cpus is a number of processors (4, 1.5)")
        if not MEMORY.fullmatch(memory):
            raise ConfigError(f"{where}: memory is a size in m or g (8g, 4096m)")
        return {"image": image, "dockerfile": dockerfile, "cpus": cpus, "memory": memory}

    def options_to_dict(self, options: dict) -> dict:
        out = {"image": options["image"]}
        if options["dockerfile"]:
            out["dockerfile"] = options["dockerfile"]
        if options["cpus"] != DEFAULT_CPUS:
            out["cpus"] = options["cpus"]
        if options["memory"] != DEFAULT_MEMORY:
            out["memory"] = options["memory"]
        return out

    def fields(self) -> list[Field]:
        return [
            Field("image", "Docker image", required=True, placeholder="omniacli-build/debian11",
                  help="the Linux the commands run in"),
            Field("dockerfile", "Built from", kind="path", placeholder="/srv/omniacli/images/debian11",
                  help="a folder of this computer with its Dockerfile; empty: the image is downloaded"),
            Field("cpus", "Processors", default=DEFAULT_CPUS, help="the most a command takes (4, 1.5)"),
            Field("memory", "Memory", default=DEFAULT_MEMORY, help="the most a command takes (8g, 4096m)"),
        ]

    def describe(self, vm: VirtualMachine) -> str:
        return f"Docker image {vm.options['image']}"

    async def state(self, vm: VirtualMachine) -> VmState:
        try:
            code, out = await ops.capture(helper("has-image", vm.options["image"]), timeout=STATE_TIMEOUT)
        except Exception as exc:  # never raises: unknown
            return VmState("unknown", str(exc))
        if code == 0:
            return VmState("running", "its image is here", ready=True)
        if code == 1:
            return VmState("stopped", "its image is not made yet")
        return VmState("unknown", (out or "").strip()[-300:] or f"the build helper exited with {code}")

    async def start(self, job: Job, vm: VirtualMachine) -> None:
        """The image made: built from its folder, else pulled."""
        args = [vm.options["image"], *([vm.options["dockerfile"]] if vm.options["dockerfile"] else [])]
        code = await ops.run(job, helper("image", *args), check=False, timeout=IMAGE_TIMEOUT)
        if code:
            raise JobFailed(f"{vm.name}: its image {vm.options['image']} could not be made (exit {code})")

    async def shutdown(self, job: Job, vm: VirtualMachine, host: VmHost | None = None) -> None:
        job.log(f"{vm.name}: a container machine has nothing running between its commands")

    async def run_command(self, job: Job, vm: VirtualMachine, host: VmHost, script: str, args: list[str],
                          timeout: float, env: dict[str, str] | None = None) -> None:
        """One container: script (a program of the image, by its path) with args."""
        builds_dir = host.builds_dir
        if builds_dir is None:
            raise JobFailed(f"{vm.name}: OmniaCLI gives no builds' folder to its machines")
        share, local = builds_dir / "vm", local_dir(builds_dir)
        for folder in (share, local, local / "home"):
            folder.mkdir(parents=True, exist_ok=True)
        bad = [k for k in (env or {}) if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)]
        if bad:
            raise JobFailed(f"{vm.name}: no variable may be named {', '.join(bad)}")
        if any("\n" in v for v in (env or {}).values()):
            raise JobFailed(f"{vm.name}: a variable's value is one line")
        folder = Path(tempfile.mkdtemp(prefix="cmd-", dir=host.private_dir))
        try:
            env_file = folder / "env"
            env_file.write_text("".join(f"{k}={v}\n" for k, v in (env or {}).items()), encoding="utf-8")
            name = f"{re.sub(r'[^a-z0-9_.-]', '-', vm.name.lower())[:60]}-{secrets.token_hex(4)}"
            code = await ops.run(job, helper("run", name, vm.options["image"], vm.options["cpus"],
                                             vm.options["memory"], str(share), str(local), str(env_file),
                                             "--", script, *args), check=False, timeout=timeout)
            if code:
                raise JobFailed(f"{script} exited with {code} on {vm.name}")
        finally:
            shutil.rmtree(folder, ignore_errors=True)
