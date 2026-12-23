# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The machine channel: the socket of a role, what it answers, and what it
never does (a service that is not CAD, another path)."""

import asyncio
import json
import os
import types
from pathlib import Path

from omniacli import machinechannel

COMPOSE = """services:
  odoo:
    image: x
  db:
    image: y
  freecad-1: &cad
    image: z
    labels:
      omniacli.kind: cad
      omniacli.cad: freecad
  solidcraft-1:
    <<: *cad
    labels:
      omniacli.kind: cad
      omniacli.cad: solidcraft
"""
PS = "\n".join(json.dumps(item) for item in (
    {"Service": "odoo", "State": "running"}, {"Service": "freecad-1", "State": "exited"},
    {"Service": "solidcraft-1", "State": "running"}))


class Restart:
    type = "compose"

    def __init__(self, project: Path, calls: list):
        self.service = str(project)
        self.calls = calls

    def command(self, action, *args):
        self.calls.append([action, *args])
        return ["printf", "%s", PS] if action == "state" else ["true"]


def project(tmp_path, with_channel=True):
    (tmp_path / "compose.yaml").write_text(COMPOSE)
    if with_channel:
        (tmp_path / "run").mkdir()
    return tmp_path


async def call(path: Path, request: bytes) -> tuple[int, dict]:
    # through the folder's descriptor too: the test's folder is longer than a socket's path
    folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        reader, writer = await asyncio.open_unix_connection(f"/proc/self/fd/{folder}/{path.name}")
    finally:
        os.close(folder)
    writer.write(request)
    await writer.drain()
    data = await reader.read()
    writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(body)


def test_what_the_channel_reads(tmp_path):
    assert machinechannel.cad_services(project(tmp_path)) == {"freecad-1": "freecad", "solidcraft-1": "solidcraft"}
    assert machinechannel.service_states(PS + "\nWARN something\n") == {
        "odoo": "running", "freecad-1": "exited", "solidcraft-1": "running"}
    assert machinechannel.service_states(json.dumps([{"Service": "a", "State": "running"}])) == {"a": "running"}
    assert machinechannel.cad_services(tmp_path / "none") == {}


def test_the_socket_of_a_role(tmp_path):
    calls = []
    folder = project(tmp_path)
    inst = types.SimpleNamespace(restart=Restart(folder, calls), key="acme-shop/test")
    other = types.SimpleNamespace(restart=Restart(tmp_path / "none", calls), key="x/test")
    systemd = types.SimpleNamespace(restart=types.SimpleNamespace(type="systemd", service="odoo"), key="y/test")

    async def run():
        channels = machinechannel.MachineChannels(lambda: [inst, other, systemd])
        await channels.sync()
        sock = folder / "run" / machinechannel.SOCKET
        assert list(channels.channels) == [folder / "run"] and sock.is_socket()
        assert sock.stat().st_mode & 0o777 == 0o660
        status, body = await call(sock, b"GET /machines HTTP/1.0\r\n\r\n")
        assert status == 200 and body == {"instance": "acme-shop/test", "machines": [
            {"name": "freecad-1", "cad": "freecad", "state": "exited", "can_start_stop": True},
            {"name": "solidcraft-1", "cad": "solidcraft", "state": "running", "can_start_stop": True}]}
        assert (await call(sock, b"POST /machines/freecad-1/start HTTP/1.0\r\n\r\n")) == (
            200, {"name": "freecad-1", "done": "start"})
        assert (await call(sock, b"POST /machines/solidcraft-1/stop HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}"))[0] == 200
        assert calls[-2:] == [["start-service", "freecad-1"], ["stop-service", "solidcraft-1"]]
        for request, status in ((b"POST /machines/odoo/stop HTTP/1.0\r\n\r\n", 404),
                                (b"POST /machines/../x/stop HTTP/1.0\r\n\r\n", 404),
                                (b"GET /machines/freecad-1/start HTTP/1.0\r\n\r\n", 405),
                                (b"POST /machines HTTP/1.0\r\n\r\n", 405),
                                (b"GET /servers HTTP/1.0\r\n\r\n", 404),
                                (b"hello\r\n\r\n", 400),
                                (b"POST /machines HTTP/1.0\r\nContent-Length: 999999\r\n\r\n", 413)):
            assert (await call(sock, request))[0] == status, request
        assert calls[-1] == ["stop-service", "solidcraft-1"]  # nothing refused reached the helper
        # the role made again: its socket is opened again
        sock.unlink()
        await channels.sync()
        assert sock.is_socket()
        # the instance removed: its socket closed and taken away
        channels.instances = lambda: []
        await channels.sync()
        assert not channels.channels and not sock.exists()
        await channels.stop()

    asyncio.run(run())
