# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The shell sandboxes are off unless OMNIACLI_SANDBOXES=1 is in /etc/default/omniacli (Carlo, 07/12/2026), as the
Odoo servers are with OMNIACLI_ODOO_SERVERS=1: without it a server has no Shell, as before the sandboxes, its
sandbox routes are refused and the package writes no sudoers line, group nor folder for them."""

import os
import subprocess
from pathlib import Path

import pytest

from omniacli import sandboxops

from .test_app import AUTH, HOST, client  # noqa: F401 (client is a fixture)

POSTINST = Path(__file__).parent.parent / "packaging" / "debian" / "files" / "postinst"


@pytest.fixture
def on_a_server(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(client.app.state.settings, "machine", "server")
    monkeypatch.delenv("OMNIACLI_SANDBOXES", raising=False)
    return client


async def test_without_the_switch_a_server_has_no_shell(on_a_server, monkeypatch):
    c = on_a_server
    assert not sandboxops.enabled()
    page = (await c.get("/servers/srv", headers={"Authorization": AUTH})).text
    assert "/servers/srv/test/shell\"" not in page and "/servers/srv/production/shell\"" not in page
    resp = await c.get("/servers/srv/test/shell", headers={"Authorization": AUTH, "Accept": "application/json"})
    assert resp.status_code == 403 and "no shell as OmniaCLI's own user" in resp.text
    # a user disabled or deleted: no sandbox helper asked
    asked = []
    for name in ("disable", "enable", "delete", "ensure"):
        monkeypatch.setattr(sandboxops, name, lambda *a, _n=name: asked.append(_n))
    post = {"Authorization": AUTH, "Origin": f"http://{HOST}"}
    assert (await c.post("/api/access/users/save", headers=post, json={
        "name": "anna", "role": "developer", "password": "anna-pass-1", "new": True})).status_code == 200
    assert (await c.post("/api/access/users/save", headers=post, json={
        "name": "anna", "role": "developer", "disabled": True})).status_code == 200
    assert (await c.post("/api/access/users/delete", headers=post, json={"name": "anna"})).status_code == 200
    assert asked == []


async def test_with_the_switch_the_shell_is_the_sandboxs(on_a_server, monkeypatch):
    c = on_a_server
    monkeypatch.setenv("OMNIACLI_SANDBOXES", "1")
    assert sandboxops.enabled()
    page = (await c.get("/servers/srv", headers={"Authorization": AUTH})).text
    assert "/servers/srv/test/shell\"" in page or "/servers/srv/production/shell\"" in page
    resp = await c.get("/servers/srv/test/shell", headers={"Authorization": AUTH, "Accept": "text/html"})
    assert resp.status_code == 200 and "sandbox" in resp.text


def run_sandbox_part(tmp_path, default: str):
    """The postinst's shell sandboxes part, with the machine's paths under tmp_path and its commands recorded."""
    text = POSTINST.read_text()
    part = text.split("SANDBOX_SUDOERS=", 1)[1].split("\n# The Odoo servers OmniaCLI creates", 1)[0]
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "default-omniacli").write_text(default)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    for name in ("visudo", "addgroup", "install", "getent"):
        code = "exit 2" if name == "getent" else "exit 0"
        (bin_dir / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\n{code}\n')
        (bin_dir / name).chmod(0o755)
    script = ("VENV=/opt/omniacli/venv\nSANDBOX_SUDOERS=" + part
              .replace("/etc/default/omniacli", str(etc / "default-omniacli"))
              .replace("/etc/sudoers.d/omniacli-sandbox", str(etc / "sudoers-sandbox"))
              .replace("/var/lib/omniacli-sandbox", str(tmp_path / "sandbox-root"))
              + '\napply_sandbox omniacli\n')
    done = subprocess.run(["sh", "-ec", script], env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout + done.stderr, (calls.read_text() if calls.exists() else ""), etc / "sudoers-sandbox"


def test_the_package_writes_nothing_for_them_without_the_switch(tmp_path):
    said, calls, sudoers = run_sandbox_part(tmp_path, "#OMNIACLI_SANDBOXES=\n")
    assert not sudoers.exists() and "addgroup" not in calls and "install" not in calls
    assert "shell sandboxes are off" in said


def test_the_package_allows_them_with_the_switch(tmp_path):
    said, calls, sudoers = run_sandbox_part(tmp_path, 'OMNIACLI_SANDBOXES="1"\n')
    assert "sandbox-helper *" in sudoers.read_text() and "addgroup" in calls
    assert "shell sandboxes allowed" in said


async def test_options_and_users_say_the_sandboxes_are_off(on_a_server, monkeypatch):
    """Off (no OMNIACLI_SANDBOXES=1, 07/12/2026): Options says so and how to switch them on, Users shows no size of
    them; on, Options has no such note and Users shows each user's size."""
    c = on_a_server
    options = (await c.get("/options", headers={"Authorization": AUTH})).text
    assert 'id="sandboxes-off"' in options and "OMNIACLI_SANDBOXES=1 in /etc/default/omniacli" in options
    assert 'id="sandbox-default-mb"' in options  # the size is kept, Save still sends it
    users = (await c.get("/users", headers={"Authorization": AUTH})).text
    assert "The disk of its shell sandbox" not in users
    monkeypatch.setenv("OMNIACLI_SANDBOXES", "1")
    options = (await c.get("/options", headers={"Authorization": AUTH})).text
    assert 'id="sandboxes-off"' not in options and 'id="sandbox-default-mb"' in options
    users = (await c.get("/users", headers={"Authorization": AUTH})).text
    assert "The disk of its shell sandbox" in users
