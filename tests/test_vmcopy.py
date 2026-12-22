# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A VM copied to a linked OmniaCLI (vmcopy.py): two OmniaCLIs, each with
the fake VBoxManage on a state of its own."""

import contextvars
import json
import sys
from pathlib import Path
from xml.sax.saxutils import quoteattr

import httpx
import pytest
import yaml

from omniacli import linkcopy, vbox, vmcopy
from omniacli.app import create_app
from omniacli.auth import hash_token
from omniacli.config import ConfigError, parse_settings

from .conftest import USER_HASH, BasicAsSession
from .test_vbox import auth

UUID = "26b4f8bc-ec48-403b-aa2a-40159342cdae"
SIDE = contextvars.ContextVar("side", default="here")


class Side:
    """An OmniaCLI, its VBoxManage being the one of its side."""

    def __init__(self, app, side):
        self.app, self.side, self.state = app, side, app.state

    async def __call__(self, scope, receive, send):
        token = SIDE.set(self.side)
        try:
            await self.app(scope, receive, send)
        finally:
            SIDE.reset(token)


class Net(httpx.AsyncBaseTransport):
    """The link's network: hook(request, send) may break it."""

    def __init__(self, app):
        self.inner, self.hook, self.blocks = httpx.ASGITransport(app=app), None, 0

    async def handle_async_request(self, request):
        self.blocks += request.url.path.endswith("/block")
        if self.hook:
            return await self.hook(request, self.inner.handle_async_request)
        return await self.inner.handle_async_request(request)


class World:
    pass


@pytest.fixture
async def world(tmp_path, monkeypatch):
    w = World()
    monkeypatch.setattr(linkcopy, "POLL_EVERY", 0.01)
    monkeypatch.setattr(vmcopy, "RETRY_WAIT", 0.01)
    monkeypatch.setattr(vmcopy, "BLOCK", 1000)
    monkeypatch.setattr(vmcopy, "MARGIN", 0)
    monkeypatch.setattr(vbox, "VBOXMANAGE", sys.executable)
    capture = vbox.capture

    async def on_side(argv, **kwargs):
        return await capture(["/usr/bin/env", f"FAKE_VBOX_STATE={tmp_path / SIDE.get()}.json", sys.executable,
                              str(Path(__file__).with_name("fake_vboxmanage.py")), *argv[1:]], **kwargs)
    monkeypatch.setattr(vbox, "capture", on_side)

    w.folder = tmp_path / "vms here" / "builder"
    (w.folder / "Logs").mkdir(parents=True)
    (w.folder / "Logs" / "VBox.log").write_text("no")
    w.disk = w.folder / "disk one.vdi"
    w.disk.write_bytes(bytes(range(256)) * 20)
    (w.folder / "builder.nvram").write_bytes(b"nvram")
    vm = {"name": "builder", "uuid": UUID, "ostype": "Windows 11 (64-bit)", "folder": str(w.folder),
          "disk": str(w.disk), "cpus": 6, "memory": 12000, "state": "poweroff", "extradata": {},
          "nics": {"1": ["bridged", "080027CF4874", "wlp1"]}, "root_password": "x", "host_key": "",
          "dvd": str(tmp_path / "only here.iso"),
          "shared_folders": [{"name": "share", "path": str(tmp_path / "only-here")},
                             {"name": "both", "path": str(tmp_path)}]}

    def write_vbox(hard_disk="disk one.vdi"):
        (w.folder / "builder.vbox").write_text(
            f'<VirtualBox xmlns="http://www.virtualbox.org/" fake={quoteattr(json.dumps(vm))}><Machine>'
            f'<HardDisk location={quoteattr(hard_disk)}/></Machine></VirtualBox>')
    w.write_vbox = write_vbox
    write_vbox()

    def state(side, **changes):
        path = tmp_path / f"{side}.json"
        data = json.loads(path.read_text()) if path.exists() else {"calls": [], "disks": {}, "vms": []}
        if changes:
            data.update(changes)
            path.write_text(json.dumps(data))
        return data
    w.state = state
    state("here", vms=[vm], bridgedifs=["wlp1"])
    state("there", bridgedifs=["eno1"], version="7.1.18r173720")

    def settings(side, auth_extra=None, links=None):
        conf = tmp_path / f"conf-{side}"
        conf.mkdir()
        if links:
            (conf / "links.yaml").write_text(yaml.safe_dump({"links": links}))
        return parse_settings({"auth": {"users": {"admin": USER_HASH}, **(auth_extra or {})},
                               "backup_dir": str(conf / "backups"), "jobs_dir": str(conf / "jobs"),
                               "servers_file": "servers.yaml"}, base_dir=conf)
    w.there_settings = settings("there", {"links": {"home": {"token": hash_token("tok"), "role": "admin"}}})
    there_app = Side(create_app(w.there_settings), "there")
    w.net = Net(there_app)
    here_app = create_app(settings("here", links={"office": {"url": "http://there.test", "token": "tok"}}),
                          link_transport=w.net)
    w.storage = tmp_path / "disk 1"
    w.storage.mkdir()

    async def post(client, path, body=None):
        return await client.post(path, json=body or {}, headers=auth() | {"Origin": str(client.base_url)})
    w.post = post

    async def copy(**changes):
        resp = await post(w.here, "/api/virtual-machines/builder/copy",
                          {"link": "office", "storage": "disk1", "memory_mb": 8192, "cpus": 4, **changes})
        assert resp.status_code == 200, resp.text
        import asyncio
        for _ in range(1000):
            data = (await w.here.get(f"/api/jobs/{resp.json()['job']}", headers=auth())).json()
            if data["status"] not in ("queued", "running"):
                return data
            await asyncio.sleep(0.02)
        raise AssertionError(data)
    w.copy = copy
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(there_app)),
                                 base_url="http://there.test") as w.there, \
            httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(here_app)),
                              base_url="http://here.test") as w.here:
        resp = await post(w.here, "/api/virtual-machines/save", {
            "name": "builder", "type": "vbox_windows", "label": "Builds", "role": "build",
            "values": {"vm": "builder", "settle": 7}, "guest_user": "me", "guest_password": "s3cret",
            "commands": {"go": {"script": "C:/go.bat"}}})
        assert resp.status_code == 200, resp.text
        resp = await post(w.there, "/api/vm-storages/save", {"name": "disk1", "folder": str(w.storage)})
        assert resp.status_code == 200, resp.text
        yield w


async def test_a_vm_is_copied_whole_and_is_a_machine_there(world):
    data = await world.copy()
    log = "\n".join(data["lines"])
    assert data["status"] == "success", log
    final = world.storage / "builder"
    assert (final / "disk one.vdi").read_bytes() == world.disk.read_bytes()
    assert (final / "builder.nvram").read_bytes() == b"nvram" and not (final / "Logs").exists()
    assert list((world.storage / ".incoming").iterdir()) == []
    [vm] = world.state("there")["vms"]
    assert (vm["uuid"], vm["memory"], vm["cpus"], vm["folder"]) == (UUID, 8192, 4, str(final))
    # what only the other computer has is off it
    assert [f["name"] for f in vm["shared_folders"]] == ["both"]
    assert vm["dvd"] == "emptydrive" and vm["nics"]["1"][0] == "nat"
    machine = yaml.safe_load(world.there_settings.virtual_machines_file.read_text())
    assert "builder" in str(machine) and "go.bat" in str(machine) and "settle: 7" in yaml.safe_dump(machine)
    assert vbox.load_passwords(world.there_settings.vm_passwords_file)[UUID]["password"] == "s3cret"
    assert "s3cret" not in log and "100%" in log
    # here it is as it was
    [before] = world.state("here")["vms"]
    assert before["memory"] == 12000 and len(before["shared_folders"]) == 2 and world.disk.is_file()
    # a second copy has nowhere to go
    again = await world.copy()
    assert again["status"] == "failed" and "already exists" in again["error"]
    page = await world.there.get("/vms", headers=auth())
    assert page.status_code == 200 and "disk1" in page.text
    page = await world.here.get("/objects/machine/builder", headers=auth())
    assert 'data-object-action="copy"' in page.text


async def test_a_network_that_drops_and_a_lost_answer(world):
    seen = []

    async def hook(request, send):
        if request.url.path.endswith("/block"):
            seen.append(1)
            if len(seen) == 2:
                raise httpx.ConnectError("down", request=request)
            if len(seen) == 4:
                # written there, the answer lost
                await send(request)
                raise httpx.ReadError("lost", request=request)
        return await send(request)
    world.net.hook = hook
    data = await world.copy()
    log = "\n".join(data["lines"])
    assert data["status"] == "success", log
    assert "trying again" in log and "answers again" in log
    assert (world.storage / "builder" / "disk one.vdi").read_bytes() == world.disk.read_bytes()


async def _stopped_half_way(world, monkeypatch):
    monkeypatch.setattr(vmcopy, "RETRY_FOR", 0.0)

    async def hook(request, send):
        if request.url.path.endswith("/block") and world.net.blocks > 4:
            raise httpx.ConnectError("down", request=request)
        return await send(request)
    world.net.hook = hook
    data = await world.copy()
    assert data["status"] == "failed" and "copy the VM again" in data["error"]
    world.net.hook, world.net.blocks = None, 0


async def test_a_copy_started_again_goes_on(world, monkeypatch):
    await _stopped_half_way(world, monkeypatch)
    rows = (await world.there.get("/api/vm-storages", headers=auth())).json()["storages"]
    assert rows[0]["incoming"][0]["vm"] == "builder" and 0 < rows[0]["incoming"][0]["have"]
    data = await world.copy()
    assert data["status"] == "success", data
    assert "are there already" in "\n".join(data["lines"])
    total = sum(f.stat().st_size for f in world.folder.iterdir() if f.is_file())
    assert world.net.blocks < total / vmcopy.BLOCK + 1
    assert (world.storage / "builder" / "disk one.vdi").read_bytes() == world.disk.read_bytes()


async def test_a_disk_that_changed_in_between_is_sent_again(world, monkeypatch):
    await _stopped_half_way(world, monkeypatch)
    world.disk.write_bytes(bytes(reversed(range(256))) * 20)
    data = await world.copy()
    assert data["status"] == "success", data
    assert (world.storage / "builder" / "disk one.vdi").read_bytes() == world.disk.read_bytes()


async def test_an_unfinished_copy_is_discarded(world, monkeypatch):
    await _stopped_half_way(world, monkeypatch)
    key = vmcopy.copy_key(UUID)
    resp = await world.post(world.there, f"/api/vm-storages/disk1/incoming/{key}/delete")
    assert resp.status_code == 200 and list((world.storage / ".incoming").iterdir()) == []


async def test_virtualbox_refuses_it_and_nothing_is_sent_again(world):
    world.state("there", register_fails=True)
    data = await world.copy()
    assert data["status"] == "failed" and "cannot be read" in data["error"]
    assert not (world.storage / "builder").exists() and world.state("there")["vms"] == []
    world.state("there", register_fails=False)
    world.net.blocks = 0
    data = await world.copy()
    assert data["status"] == "success" and world.net.blocks == 0


async def test_what_is_refused(world, tmp_path):
    vms = world.state("here")["vms"]
    for state in ("running", "saved"):
        vms[0]["state"] = state
        world.state("here", vms=vms)
        resp = await world.post(world.here, "/api/virtual-machines/builder/copy", {"link": "office", "storage": "disk1"})
        assert resp.status_code == 400 and "shut it down first" in resp.json()["error"]
    vms[0]["state"] = "poweroff"
    world.state("here", vms=vms)
    # the parent of a snapshot elsewhere: only the .vbox tells it
    world.write_vbox("/elsewhere/parent.vdi")
    data = await world.copy()
    assert data["status"] == "failed" and "/elsewhere/parent.vdi" in data["error"]
    world.write_vbox()
    world.state("there", version="6.1.50r1")
    data = await world.copy()
    assert data["status"] == "failed" and "an older one cannot open" in data["error"]
    data = await world.copy(storage="nowhere")
    assert data["status"] == "failed" and "No storage nowhere" in data["error"]
    resp = await world.here.get("/api/vm-copies/targets?link=office", headers=auth())
    assert [s["name"] for s in resp.json()["storages"]] == ["disk1"]
    resp = await world.post(world.there, "/api/vm-storages/save", {"name": "disk2", "folder": str(tmp_path / "no")})
    assert resp.status_code == 400 and "does not exist" in resp.json()["error"]


def test_paths_and_storages():
    for bad in ("", "/etc/passwd", "../x", "a/../../x", "a//b", "a\\b"):
        with pytest.raises(vmcopy.CopyRefused):
            vmcopy.relative(bad)
    for bad in ({"Disk 1": "/a"}, {"a": "b"}, {"a": "/x", "b": "/x/"}, {"a": "/x/../y"}, ["a"]):
        with pytest.raises(ConfigError):
            vmcopy.parse_storages(bad)
    assert vmcopy.parse_storages(None) == {}
