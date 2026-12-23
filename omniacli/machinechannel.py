# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The machine channel: how what runs in a workspace's instance talks to the
OmniaCLI of its machine (docs/workspaces.md, The machine channel).

The containers of a workspace reach nothing of the machine (the firewall,
workspacehelper.firewall), and OmniaCLI listens on 127.0.0.1 only. So no
network: OmniaCLI opens one Unix socket per role of an instance whose
template has a channel (channel_group), in the role's folder run/, which the
template mounts read only into its Odoo service only. The socket says who
calls: an answer is about that role's project, never another's; no token.

The socket speaks plain HTTP/1.0 with JSON, one request per connection, and
only what is needed:

    GET  /machines                 the CAD services of the project: name,
                                   which CAD (label omniacli.cad), state
    POST /machines/<name>/start    start one of them (compose-helper
    POST /machines/<name>/stop     start-service / stop-service)

Every CAD service of the project is there and may be started and stopped
(the composition, which will say more narrowly what an Odoo may do, is not
made yet). The socket's folder is OmniaCLI's user's with the group the Odoo
service runs with, setgid, mode 2750, so the socket is 0660 of that group:
nobody else on the machine connects to it."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import socket
from pathlib import Path
from typing import Callable, Iterable

import yaml

from . import stacktemplates
from .config import Instance
from .ops import capture

_logger = logging.getLogger(__name__)

SOCKET = "omniacli.sock"
# how often the sockets follow the instances (made, removed, recreated)
SYNC_SECONDS = 15
# a request: its line and headers, its body (none is needed), its time
MAX_HEAD = 8192
MAX_BODY = 65536
REQUEST_TIMEOUT = 10
# docker compose up -d of a desktop may pull nothing but still take a while
ACTION_TIMEOUT = 180
STATE_TIMEOUT = 30
MACHINE = re.compile(r"/machines/([A-Za-z0-9][A-Za-z0-9_.-]{0,62})/(start|stop)")
REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed",
           408: "Request Timeout", 413: "Payload Too Large", 500: "Internal Server Error",
           502: "Bad Gateway"}


def channel_folder(instance: Instance) -> Path | None:
    """The role's channel folder, None when the instance has none (not a
    compose project, or made from a template without channel_group)."""
    if instance.restart.type != "compose":
        return None
    folder = Path(instance.restart.service) / stacktemplates.CHANNEL_SOURCE[2:]
    return folder if folder.is_dir() else None


def cad_services(project: Path) -> dict[str, str]:
    """{service: which CAD} of the project's compose.yaml (written by the root
    helper, readable by everyone, docs/workspaces.md)."""
    try:
        data = yaml.safe_load((project / "compose.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict):
        return {}
    return {name: stacktemplates.cad_type(svc) for name, svc in services.items()
            if isinstance(svc, dict) and stacktemplates.is_cad(svc)}


def service_states(ps_json: str) -> dict[str, str]:
    """{service: running, exited, ...} from docker compose ps -a --format json
    (as ops.compose_state reads it)."""
    states = {}
    for line in ps_json.splitlines():
        line = line.strip()
        try:
            items = json.loads(line) if line.startswith("[") else [json.loads(line)] if line.startswith("{") else []
        except ValueError:
            continue
        for item in items:
            if isinstance(item, dict) and item.get("Service"):
                states[str(item["Service"])] = str(item.get("State") or "")
    return states


class Channel:
    """The socket of one role of an instance."""

    def __init__(self, instance: Instance, folder: Path):
        self.instance = instance
        self.path = folder / SOCKET
        self.server: asyncio.AbstractServer | None = None
        # one start or stop of the project at a time
        self.lock = asyncio.Lock()

    @property
    def project(self) -> Path:
        return Path(self.instance.restart.service)

    async def open(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()  # a socket left by an OmniaCLI that stopped
        # bound through the folder's descriptor: a role's folder on a
        # workspace's disk may be longer than the 108 bytes of a socket's path
        folder = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(f"/proc/self/fd/{folder}/{SOCKET}")
            os.chmod(self.path, 0o660)
            self.server = await asyncio.start_unix_server(self.handle, sock=sock)
        except BaseException:
            sock.close()
            raise
        finally:
            os.close(folder)

    def is_open(self) -> bool:
        """Open, and its socket still there (a role folder made again)."""
        return self.server is not None and self.path.is_socket()

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        with contextlib.suppress(OSError):
            if self.path.is_socket():
                self.path.unlink()

    async def machines(self) -> list[dict]:
        cads = cad_services(self.project)
        code, out = await capture(self.instance.restart.command("state"), timeout=STATE_TIMEOUT)
        states = service_states(out) if code == 0 else {}
        return [{"name": name, "cad": cad, "state": states.get(name, "missing" if code == 0 else "unknown"),
                 "can_start_stop": True}
                for name, cad in sorted(cads.items())]

    async def answer(self, method: str, path: str) -> tuple[int, dict]:
        if path == "/machines":
            if method != "GET":
                return 405, {"error": "GET /machines"}
            return 200, {"instance": self.instance.key, "machines": await self.machines()}
        found = MACHINE.fullmatch(path)
        if not found:
            return 404, {"error": f"no {path}: GET /machines, POST /machines/<name>/start|stop"}
        if method != "POST":
            return 405, {"error": f"POST {path}"}
        name, action = found.groups()
        if name not in cad_services(self.project):
            return 404, {"error": f"{name} is not a CAD machine of {self.instance.key}"}
        async with self.lock:
            _logger.warning("machine channel of %s: %s %s", self.instance.key, action, name)
            code, out = await capture(self.instance.restart.command(f"{action}-service", name),
                                      timeout=ACTION_TIMEOUT)
        if code:
            return 502, {"error": f"{action} {name} failed", "output": out[-2000:]}
        return 200, {"name": name, "done": action}

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            status, body = await asyncio.wait_for(self._request(reader), REQUEST_TIMEOUT)
            if status == 0:
                status, body = await self.answer(*body)
        except asyncio.TimeoutError:
            status, body = 408, {"error": "the request did not arrive in time"}
        except Exception:  # a bug here must not stop the channel
            _logger.exception("machine channel of %s", self.instance.key)
            status, body = 500, {"error": "internal error"}
        data = json.dumps(body).encode()
        head = (f"HTTP/1.0 {status} {REASONS.get(status, '')}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n").encode()
        with contextlib.suppress(OSError):
            writer.write(head + data)
            await writer.drain()
            writer.close()

    async def _request(self, reader: asyncio.StreamReader):
        """(0, (method, path)) of a request read whole, else (status, error)."""
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.LimitOverrunError:
            return 413, {"error": "headers too long"}
        except asyncio.IncompleteReadError:
            return 400, {"error": "no request"}
        if len(head) > MAX_HEAD:
            return 413, {"error": "headers too long"}
        lines = head.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            return 400, {"error": "not an HTTP request"}
        headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)}
        length = headers.get("content-length", "0")
        if not length.isdigit() or int(length) > MAX_BODY:
            return 413, {"error": "body too long"}
        if int(length):
            await reader.readexactly(int(length))  # read and not used: nothing takes a body yet
        return 0, (parts[0], parts[1].split("?", 1)[0])


class MachineChannels:
    """The sockets of every instance that has a channel, following them."""

    def __init__(self, instances: Callable[[], Iterable[Instance]]):
        self.instances = instances
        self.channels: dict[Path, Channel] = {}
        self.task: asyncio.Task | None = None

    async def sync(self) -> None:
        wanted = {}
        for instance in self.instances():
            folder = channel_folder(instance)
            if folder is not None:
                wanted[folder] = instance
        for folder in [f for f in self.channels if f not in wanted]:
            await self.channels.pop(folder).close()
        for folder, instance in wanted.items():
            channel = self.channels.get(folder)
            if channel is not None and channel.is_open():
                channel.instance = instance
                continue
            if channel is not None:
                await channel.close()
            channel = Channel(instance, folder)
            try:
                await channel.open()
            except OSError as exc:
                _logger.warning("machine channel of %s not opened: %s", instance.key, exc)
                continue
            self.channels[folder] = channel

    async def _loop(self) -> None:
        while True:
            try:
                await self.sync()
            except Exception:
                _logger.exception("machine channels")
            await asyncio.sleep(SYNC_SECONDS)

    def start(self) -> None:
        self.task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None
        for channel in self.channels.values():
            await channel.close()
        self.channels.clear()
