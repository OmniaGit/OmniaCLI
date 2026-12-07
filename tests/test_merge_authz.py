# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The routes the merge of 07/12/2026 brought (new Odoo servers, their test
and develop servers, their repositories, Delete server, VirtualBox machines)
under this machine's rules: a token (MCP or CI, whatever its level) acts
only through /api/v1 and MCP, a person of workspaces only reaches its
workspaces' routes, a link reaches them only as the routes of the machine's
admins it already reaches (Servers' Save, the analog), and every refusal is
said before anything is made."""

import dataclasses

import pytest

from .test_api_v1 import token
from .test_app import AUTH, HOST, access, client  # noqa: F401 (client is a fixture)
from .test_workspaces import post_as, workspaces  # noqa: F401 (workspaces is a fixture)

# (method, path): the routes added by the merge, with a body that passes no check (nothing is ever made)
NEW_ROUTES = [
    ("GET", "/config/new-odoo"),
    ("POST", "/api/servers/create-odoo"),
    ("POST", "/api/servers/srv/children/create"),
    ("POST", "/api/servers/srv/repositories/add"),
    ("POST", "/api/servers/srv/repositories/remove"),
    ("POST", "/api/servers/srv/remove"),
    ("GET", "/vms"),
    ("POST", "/api/vms/create"),
    ("POST", "/api/vms/x/start"),
    ("POST", "/api/vms/x/shutdown"),
    ("POST", "/api/vms/x/poweroff"),
    ("POST", "/api/vms/x/template/set"),
    ("POST", "/api/vms/x/template/unset"),
    ("POST", "/api/vms/x/password"),
]
REFUSED = (401, 403)


async def ask(client, method, path, headers):
    if method == "GET":
        return await client.get(path, headers=headers)
    return await client.post(path, headers={**headers, "Content-Type": "application/json"}, json={})


@pytest.mark.parametrize("kind", ["admin token", "CI token", "neutralized token"])
async def test_a_token_acts_through_none_of_the_new_routes(client, kind):  # noqa: F811
    more = {"ci": True} if kind == "CI token" else {"neutralized_only": True} if kind == "neutralized token" else {}
    headers = await token(client, kind.replace(" ", "-"), "admin", **more)
    assert (await client.get("/api/info", headers=headers)).status_code == 200
    # a token reads the pages, as every page of the machine's admins (Servers, Users): it acts on none
    for method, path in [r for r in NEW_ROUTES if r[0] == "POST"]:
        resp = await ask(client, method, path, headers)
        assert resp.status_code in REFUSED, (kind, method, path, resp.status_code, resp.text[:200])


async def test_a_person_of_workspaces_reaches_none_of_them(workspaces, client):  # noqa: F811
    # mario is the admin of acme, which holds srv: logged in, its workspace's page opens
    assert (await client.get("/workspaces/acme", headers=post_as("mario"))).status_code == 200
    for method, path in NEW_ROUTES:
        resp = await ask(client, method, path, post_as("mario"))
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text[:200])


@pytest.mark.parametrize("role", ["user", "developer"])
async def test_a_link_below_admin_reaches_none_of_them(client, role):  # noqa: F811
    data = (await access(client, "links/save", {"name": f"ops-{role}", "role": role, "new": True})).json()
    headers = {"Authorization": f"Bearer {data['token']}"}
    assert (await client.get("/api/info", headers=headers)).json()["role"] == role
    for method, path in NEW_ROUTES:
        resp = await ask(client, method, path, headers)
        assert resp.status_code == 403, (role, method, path, resp.status_code, resp.text[:200])


async def test_a_link_admin_acting_as_a_developer_is_a_developer_there(client):  # noqa: F811
    assert (await access(client, "users/save", {"name": "anna", "role": "developer", "password": "anna-pass-1",
                                                "new": True})).status_code == 200
    data = (await access(client, "links/save", {"name": "ops", "role": "admin", "user": "anna", "new": True})).json()
    headers = {"Authorization": f"Bearer {data['token']}"}
    assert (await client.get("/api/info", headers=headers)).json()["role"] == "developer"
    for method, path in NEW_ROUTES:
        resp = await ask(client, method, path, headers)
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text[:200])


async def test_a_sandbox_shell_is_never_a_tokens_nor_a_customers(workspaces, client, monkeypatch):  # noqa: F811
    """On a server the Shell opens in the sandbox of who asks: a token, a person of workspaces and a link that
    acts for nobody have none (sandboxhelper.py)."""
    settings = client.app.state.settings
    monkeypatch.setattr(settings, "machine", "server")
    admin_token = await token(client, "boss", "admin")
    assert (await client.get("/api/info", headers=admin_token)).status_code == 200
    assert (await client.get("/workspaces/acme", headers=post_as("mario"))).status_code == 200
    for headers in (admin_token, post_as("mario")):
        resp = await client.get("/servers/srv/test/shell", headers={**headers, "Accept": "text/html"})
        assert resp.status_code in (*REFUSED, 404), (headers, resp.status_code)


async def test_a_new_odoo_server_never_takes_a_workspaces_git_credentials(workspaces, client):  # noqa: F811
    """New Odoo server's «credentials of another server» (credentials_from): a workspace's credentials are its own
    (the git fence, Carlo 02/12/2026), never copied to a server of the machine; refused before anything is made."""
    settings = client.app.state.settings
    file = settings.credentials_file
    before = file.read_text() if file is not None and file.exists() else None
    resp = await client.post("/api/servers/create-odoo", headers=post_as("admin"), json={
        "name": "fresh", "version": "19.0", "credentials_from": "srv",
        "repositories": [{"name": "odoo", "url": "https://github.com/odoo/odoo.git", "production_branch": "19.0"}]})
    assert resp.status_code == 400 and "stay its own" in resp.json()["error"], resp.text
    assert (file.read_text() if file is not None and file.exists() else None) == before
    assert "fresh" not in settings.servers


async def test_the_token_of_a_disabled_person_stops_with_it(workspaces, client, monkeypatch):  # noqa: F811
    """A token that acts for a person (an OAuth grant, a workspace's token made for one: Settings.token_person)
    stops when its person is disabled; enabled again, it works again."""
    settings = client.app.state.settings
    made = (await client.post("/api/workspaces/acme/tokens/save", headers=post_as("mario"),
                              json={"name": "acme-bot", "role": "user", "new": True})).json()
    assert made.get("token"), made
    bot = {"Authorization": f"Bearer {made['token']}"}
    real = settings.token_person
    # the token made for mario, as an OAuth grant of his is (oauth.py: its grant's user)
    monkeypatch.setattr(settings, "token_person", lambda name: "mario" if name == "acme-bot" else real(name))
    assert (await client.get("/api/servers", headers=bot)).status_code == 200
    settings.disabled.add("mario")
    try:
        assert (await client.get("/api/servers", headers=bot)).status_code == 401
    finally:
        settings.disabled.discard("mario")
    assert (await client.get("/api/servers", headers=bot)).status_code == 200


def child_of_the_machines_production(settings):
    """srv: a production of the machine (no test); child: acme's test server, its parent srv."""
    srv = settings.servers["srv"]
    settings.servers["child"] = dataclasses.replace(
        srv, name="child", instances={"test": dataclasses.replace(srv.test, server="child")},
        stage="test", parent="srv")
    settings.servers["srv"] = dataclasses.replace(srv, instances={"production": srv.production})
    settings.workspaces["acme"].servers[:] = ["child"]


async def test_a_test_server_is_no_way_to_its_parents_production(workspaces, client):  # noqa: F811
    """child/production is its parent's production (Settings.instance): a person who does not reach the parent
    reaches neither through the child (review of the merge, B1)."""
    child_of_the_machines_production(client.app.state.settings)
    assert (await client.get("/api/servers/srv/production/log", headers=post_as("mario"))).status_code == 403
    assert (await client.get("/api/servers/child/production/log", headers=post_as("mario"))).status_code == 403
    for path in ("/servers/child/production/restart", "/servers/child/merge"):
        assert (await client.post(path, headers=post_as("mario"))).status_code == 403, path
    # the machine's admin reaches both, as before
    assert (await client.get("/api/servers/child/production/log", headers={"Authorization": AUTH})).status_code == 200


async def test_a_token_of_some_servers_reaches_no_alias_out_of_them(workspaces, client):  # noqa: F811
    child_of_the_machines_production(client.app.state.settings)
    resp = await access(client, "tokens/save", {"name": "kid", "role": "developer", "servers": ["child"], "new": True})
    assert resp.status_code == 200, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['token']}"}
    assert (await client.get("/api/v1/instances/child/production", headers=headers)).status_code == 404
    assert (await client.get("/api/v1/instances/srv/production", headers=headers)).status_code == 404


async def test_nothing_is_made_of_a_workspaces_server_here(workspaces, client, monkeypatch):  # noqa: F811
    """A test or develop server, a repository: made of a server of the machine only, never of a workspace's, whose
    git credentials stay in its fence (review of the merge, S7)."""
    from omniacli import odooservers
    monkeypatch.setattr(odooservers, "managed", lambda server: True)
    assert client.app.state.settings.workspace_of("srv") == "acme"
    for path in ("/api/servers/srv/children/create", "/api/servers/srv/repositories/add"):
        resp = await client.post(path, headers={"Authorization": AUTH, "Origin": f"http://{HOST}"},
                                 json={"stage": "test", "name": "srv-test", "url": "https://github.com/x/y.git"})
        assert resp.status_code == 400 and "of the workspace acme" in resp.text, (path, resp.text[:200])


async def test_only_an_admin_who_logs_in_here_reaches_the_virtual_machines(client, monkeypatch):  # noqa: F811
    """A link of role admin (a central's admins, any on_behalf) reads no VM's root password and makes no VM: the
    menu shows them to the admins who log in here only, and so do their routes (review of the merge, S5)."""
    from omniacli import vbox
    monkeypatch.setattr(vbox, "available", lambda: True)
    data = (await access(client, "links/save", {"name": "central", "role": "admin", "new": True})).json()
    headers = {"Authorization": f"Bearer {data['token']}"}
    assert (await client.get("/api/info", headers=headers)).json()["role"] == "admin"
    for method, path in [("GET", "/vms"), ("POST", "/api/vms/x/password"), ("POST", "/api/vms/create")]:
        resp = await ask(client, method, path, headers)
        assert resp.status_code == 403 and "logs in here" in resp.text, (path, resp.status_code, resp.text[:200])
