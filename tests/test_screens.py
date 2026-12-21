# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The screen of a virtual machine in a page (screens.py, vboxscreen.py),
here and through a link. VirtualBox itself is played by a program: the binding
is tried by hand on a real VM."""
import json
import struct
import sys
import time
import zlib
from pathlib import Path

import yaml
from starlette.testclient import TestClient

from omniacli import vboxscreen
from omniacli.app import create_app
from omniacli.config import parse_settings
from omniacli.vboxtype import VBoxLinux

from .conftest import LINK_TOKEN, USER_HASH
from .test_shell import browser, closed, customer_server  # noqa: F401 (fixture)
from .test_vbox import fake_vbox  # noqa: F401 (fixture)

URL = "/vms/builder/screen/ws"
# a VM of 4x40 pixels; it is off once, a click paints a row, a key ends it
PLAYED = """
import sys
sys.path.insert(0, {folder!r})
import vboxscreen

class Screen:
    session, looks, data = None, 0, bytearray(4 * 40 * 4)
    @property
    def running(self):
        self.looks += 1
        return self.looks > 1
    def take(self):
        self.session = self
        return True
    def leave(self):
        self.session = None
        open({log!r}, "a").write("left ")
    def shot(self):
        return 4, 40, bytes(self.data)
    def mouse(self, x, y, wheel, buttons):
        open({log!r}, "a").write("mouse ")
        self.data[y * 16:y * 16 + 16] = bytes([buttons]) * 16
    def keys(self, codes):
        raise ValueError("a key")
vboxscreen.Screen = lambda uuid: Screen()
vboxscreen.main()
"""


def test_only_the_strips_that_changed_are_sent():
    width, height = 4, 40
    old = bytes(width * height * 4)
    assert vboxscreen.changed(old, old, width, height) == []
    new = bytearray(old)
    new[39 * 16] = 7  # the last strip is of 8 rows
    assert vboxscreen.changed(old, bytes(new), width, height) == [(32, 8)]
    new[16 * 16] = 7
    # those that touch are one
    strips = vboxscreen.changed(old, bytes(new), width, height)
    assert strips == [(16, 24)]
    data = vboxscreen.frame(bytes(new), width, height, strips)
    assert struct.unpack(">HHHHH", data[:10]) == (4, 40, 1, 16, 24)
    assert zlib.decompress(data[10:]) == bytes(new[16 * 16:])


def played(tmp_path, monkeypatch):
    log = tmp_path / "log.txt"
    script = tmp_path / "played.py"
    script.write_text(PLAYED.format(folder=str(Path(vboxscreen.__file__).parent), log=str(log)))

    async def command(self, vm):
        return [sys.executable, str(script), "x"]
    monkeypatch.setattr(VBoxLinux, "screen_command", command)
    return log


def machine(settings):
    settings.virtual_machines_file.write_text(yaml.safe_dump(
        {"builder": {"type": "vbox_linux", "vm": "debian13"}}))


def until(ws, wanted):
    """What comes up to the first message that wanted accepts."""
    for _ in range(50):
        got = ws.receive()
        got = json.loads(got["text"]) if got.get("text") else got.get("bytes")
        if wanted(got):
            return got
    raise AssertionError("it did not come")


def use(ws, log):
    until(ws, lambda m: m == {"state": "off"})
    until(ws, lambda m: m == {"state": "on", "absolute": True})
    first = until(ws, lambda m: isinstance(m, bytes))
    assert struct.unpack(">HHHHH", first[:10]) == (4, 40, 1, 0, 40)
    ws.send_text(json.dumps({"ack": 1}))
    ws.send_text(json.dumps({"m": [1, 20, 0, 1]}))
    second = until(ws, lambda m: isinstance(m, bytes))
    assert struct.unpack(">HHHHH", second[:10]) == (4, 40, 1, 16, 16)
    assert zlib.decompress(second[10:])[4 * 16:5 * 16] == b"\1" * 16
    assert "mouse" in log.read_text()


def test_the_screen_of_a_machine(env, tmp_path, monkeypatch, fake_vbox):  # noqa: F811
    fake_vbox()
    machine(env["settings"])
    log = played(tmp_path, monkeypatch)
    app = create_app(env["settings"])
    with TestClient(app) as c:
        page = c.get("/vms/builder/screen", headers=browser(app, "admin"))
        assert page.status_code == 200 and URL in page.text
        assert "/vms/builder/screen" in c.get("/vms", headers=browser(app, "admin")).text
        assert "/vms/builder/screen" in c.get("/objects/machine/builder", headers=browser(app, "admin")).text
        assert c.get("/vms/none/screen", headers=browser(app, "admin")).status_code == 404
        assert c.get("/vms/builder/screen", headers=browser(app, "dev")).status_code == 403
        with c.websocket_connect(URL, headers=browser(app, "dev")) as ws:
            assert closed(ws) == (1008, "The admin role is required")
        with c.websocket_connect(URL.replace("builder", "none"), headers=browser(app, "admin")) as ws:
            assert closed(ws) == (1008, "No virtual machine none")
        with c.websocket_connect(URL, headers=browser(app, "admin")) as ws:
            use(ws, log)
            # its program ends: the page is told why
            ws.send_text(json.dumps({"k": [1]}))
            assert closed(ws) == (1011, "The screen: ValueError: a key")
        log.write_text("")
        with c.websocket_connect(URL, headers=browser(app, "admin")) as ws:
            use(ws, log)
        # the page closed: the machine is let go
        end = time.monotonic() + 5
        while "left" not in log.read_text() and time.monotonic() < end:
            time.sleep(0.05)
        assert "left" in log.read_text()
    events = [e["detail"] for e in app.state.access_log.recent() if e["event"] == "screen"]
    assert "builder opened" in events and "builder closed after 0 min" in events


def test_a_machine_at_work_is_only_looked_at(env, tmp_path, monkeypatch, fake_vbox):  # noqa: F811
    fake_vbox()
    machine(env["settings"])
    log = played(tmp_path, monkeypatch)
    app = create_app(env["settings"])
    busy = [True]
    monkeypatch.setattr(app.state.jobs, "is_busy", lambda key: busy[0] and key == "vm/builder")
    with TestClient(app) as c:
        with c.websocket_connect(URL, headers=browser(app, "admin")) as ws:
            until(ws, lambda m: m == {"held": "a job runs on it"})
            until(ws, lambda m: isinstance(m, bytes))
            ws.send_text(json.dumps({"ack": 1}))
            ws.send_text(json.dumps({"m": [1, 20, 0, 1]}))
            time.sleep(0.5)
            assert not log.exists() or "mouse" not in log.read_text()
            busy[0] = False
            until(ws, lambda m: m == {"held": ""})
            ws.send_text(json.dumps({"m": [1, 20, 0, 1]}))
            until(ws, lambda m: isinstance(m, bytes))
            assert "mouse" in log.read_text()


def test_the_screen_through_a_link(env, tmp_path, monkeypatch, fake_vbox, customer_server):  # noqa: F811
    fake_vbox()
    machine(env["settings"])
    log = played(tmp_path, monkeypatch)
    customer, url = customer_server
    customer.state.settings.links["omnia"].role = "admin"
    conf = tmp_path / "mine"
    conf.mkdir()
    (conf / "links.yaml").write_text(yaml.safe_dump({"links": {"cliente": {
        "url": url, "token": LINK_TOKEN, "users": ["viewer"]}}}))
    mine = create_app(parse_settings({
        "auth": {"users": {"admin": USER_HASH, "viewer": {"password": USER_HASH, "role": "user"}}},
        "backup_dir": str(tmp_path / "my-backups"), "jobs_dir": str(tmp_path / "my-jobs"),
        "servers_file": "servers.yaml"}, base_dir=conf))
    with TestClient(mine) as c:
        page = c.get("/links/cliente/vms/builder/screen", headers=browser(mine, "admin")).text
        assert "/links/cliente" + URL in page
        with c.websocket_connect("/links/cliente" + URL, headers=browser(mine, "admin")) as ws:
            use(ws, log)
        with c.websocket_connect("/links/cliente" + URL, headers=browser(mine, "viewer")) as ws:
            assert closed(ws) == (1008, "The admin role is required")
        with c.websocket_connect("/links/nope" + URL, headers=browser(mine, "admin")) as ws:
            assert closed(ws) == (1008, "No link nope")
