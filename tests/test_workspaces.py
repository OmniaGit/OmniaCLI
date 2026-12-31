# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Workspaces: a customer's users see the servers of their workspaces only,
with their role there, and nothing of the machine."""
import base64
import json
import re

import pytest
import yaml
from fastapi.routing import APIRoute, APIWebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from omniacli.app import WORKSPACE_ROUTES, create_app
from omniacli.auth import hash_password
from omniacli.config import (
    DEFAULT_STORAGE,
    Access,
    ConfigError,
    Workspace,
    load_workspaces,
    parse_auth,
    StorageListError,
    parse_storage_roots,
    parse_workspaces,
    save_workspaces,
    server_to_dict,
    web_names,
)
from omniacli.sessions import COOKIE

from .conftest import PASSWORD
from .test_app import AUTH, HOST, POST, client, wait_job  # noqa: F401 - the client fixture

ORIGIN = f"http://{HOST}"


def basic(user: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{PASSWORD}".encode()).decode()}


def post_as(user: str) -> dict:
    return {**basic(user), "Origin": ORIGIN}


@pytest.fixture
def workspaces(env):
    """acme holds srv (mario its admin, luca a user there); beta holds
    nothing (eva a developer there); zoe is in no workspace."""
    settings = env["settings"]
    password = hash_password(PASSWORD, iterations=1000)
    names = ("mario", "luca", "eva", "zoe")
    settings.set_web_access(Access(users={n: password for n in names}, roles={n: "workspace" for n in names}))
    settings.workspaces = {
        "acme": Workspace("acme", "ACME", "acme.example.com", servers=["srv"],
                          members={"mario": "admin", "luca": "user"}),
        "beta": Workspace("beta", members={"eva": "developer"}),
    }
    return settings


def test_parse_workspaces(tmp_path):
    found = parse_workspaces({"acme": {"label": "ACME", "domain": "ACME.example.com", "storage": "/srv/omniacli",
                                       "limits": {"disk_gb": 100, "cpus": 2.5, "instances": 3},
                                       "servers": ["srv", "srv"], "members": {"mario": "admin"}}},
                             ("/srv/omniacli",))
    acme = found["acme"]
    assert (acme.domain, acme.servers, acme.limits) == ("acme.example.com", ["srv"],
                                                        {"disk_gb": 100, "cpus": 2.5, "instances": 3})
    save_workspaces(tmp_path / "w.yaml", found)
    assert load_workspaces(tmp_path / "w.yaml", ("/srv/omniacli",)) == found
    assert load_workspaces(tmp_path / "none.yaml") == {}
    for bad, message in (
            ({"Acme": {}}, "lower case"), ({"-a": {}}, "lower case"),
            ({"a": {"domain": "not a domain"}}, "not a domain name"),
            ({"a": {"limits": {"disk_gb": 0}}}, "positive"), ({"a": {"limits": {"instances": 1.5}}}, "whole"),
            ({"a": {"limits": {"ram": 1}}}, "not one of"), ({"a": {"servers": ["../x"]}}, "not a server name"),
            ({"a": {"members": {"mario": "workspace"}}}, "role must be one of"),
            ({"a": {"members": {"ma rio": "user"}}}, "not a user name"),
            ({"a": {"servers": ["srv"]}, "b": {"servers": ["srv"]}}, "in two workspaces"),
            ({"a": {"domain": "x.example.com"}, "b": {"domain": "x.example.com"}}, "in two workspaces")):
        with pytest.raises(ConfigError, match=message):
            parse_workspaces(bad, ("/srv/omniacli",))
    # storages: a name and a folder; the workspaces use the name
    assert parse_storage_roots({"storage": {"main": "/srv/omniacli/", "disk2": "/data"}}) == {
        "main": "/srv/omniacli", "disk2": "/data"}
    # a storage taken out of the main configuration is kept: the workspace is unusable, OmniaCLI starts
    assert parse_workspaces({"a": {"storage": "elsewhere"}}, {"main": "/srv/omniacli"})["a"].storage == "elsewhere"
    # none listed: the default storage; empty: none
    for data in (None, {}, {"storage": None}):
        assert parse_storage_roots(data) == {"default": DEFAULT_STORAGE} == {"default": "/srv/omniacli/default_workspace"}
    assert parse_storage_roots({"storage": {}}) == {}
    for bad, message in (({"main": "srv"}, "absolute"), ({"Main": "/srv"}, "not a storage name"),
                         ({"a" * 33: "/srv"}, "not a storage name"), ({"a": "/srv", "b": "/srv/"}, "same folder"),
                         ("/srv", "must be")):
        with pytest.raises(ConfigError, match=message):
            parse_storage_roots({"storage": bad})
    # the list of folders of before: refused with what to write instead (OmniaCLI starts: Settings)
    with pytest.raises(StorageListError, match="give each a name.*default: /srv/omniacli/default_workspace"):
        parse_storage_roots({"storage": ["/srv/omniacli/default_workspace"]})
    # a user of workspaces only; never a link or a token
    access = parse_auth({"users": {"mario": {"password": "x", "role": "workspace"}}}, need_user=False)
    assert access.roles == {"mario": "workspace"}
    with pytest.raises(ConfigError, match="role must be one of"):
        parse_auth({"links": {"x": {"token": "sha256$" + "0" * 64, "role": "workspace"}}}, need_user=False)


async def test_a_workspace_user_sees_its_servers_only(workspaces, client, env):
    # mario, admin of acme: srv, nothing of the machine
    page = (await client.get("/", headers=basic("mario"))).text
    assert "/servers/srv" in page and "This machine" not in page
    assert "/config" not in page and "/users" not in page and 'href="/workspaces/acme"' in page
    page = (await client.get("/servers/srv", headers=basic("mario"))).text
    assert "/servers/srv/test/restart" in page and "/test/shell" not in page and "/test/psql" not in page
    assert [s["name"] for s in (await client.get("/api/servers", headers=basic("mario"))).json()] == ["srv"]
    metrics = (await client.get("/api/metrics", headers=basic("mario"))).json()
    assert metrics["machine"] == [] and set(metrics["instances"]) == {"srv/production", "srv/test"}
    # eva, of beta: no srv anywhere
    assert "/servers/srv" not in (await client.get("/", headers=basic("eva"))).text
    assert (await client.get("/api/servers", headers=basic("eva"))).json() == []
    assert (await client.get("/api/metrics", headers=basic("eva"))).json()["instances"] == {}
    for url in ("/servers/srv", "/servers/srv/test/log", "/api/servers/srv/test/log",
                "/api/servers/srv/test/backups", "/x/odoo/servers/srv/test/addons"):
        resp = await client.get(url, headers=basic("eva"))
        assert resp.status_code == 403 and "workspaces" in resp.json()["detail"], url
    assert (await client.post("/servers/srv/test/restart", headers=post_as("eva"))).status_code == 403
    # zoe, in no workspace: an empty Dashboard
    assert (await client.get("/api/servers", headers=basic("zoe"))).json() == []
    # luca, a user in acme: restarts, does not pull
    assert (await client.post("/servers/srv/test/pull", headers=post_as("luca"))).status_code == 403
    resp = await client.post("/servers/srv/test/restart", headers=post_as("luca"), follow_redirects=False)
    assert resp.status_code == 303
    job_id = resp.headers["location"].rsplit("/", 1)[1]
    await wait_job(client, job_id)
    # the job: seen in acme, not in beta
    assert job_id in [j["id"] for j in (await client.get("/api/jobs", headers=basic("mario"))).json()["jobs"]]
    assert (await client.get("/api/jobs", headers=basic("eva"))).json()["jobs"] == []
    assert job_id not in (await client.get("/jobs", headers=basic("eva"))).text
    assert (await client.get(f"/jobs/{job_id}", headers=basic("eva"))).status_code == 403
    assert (await client.get(f"/api/jobs/{job_id}", headers=basic("mario"))).status_code == 200
    # the machine's users see everything, as before
    assert (await client.get("/config", headers={"Authorization": AUTH})).status_code == 200
    assert job_id in [j["id"] for j in (await client.get("/api/jobs", headers={"Authorization": AUTH})).json()["jobs"]]


def _sample(path: str) -> str:
    values = {"server": "srv", "role": "test", "plugin": "odoo", "workspace": "acme"}
    return re.sub(r"\{(\w+)(:path)?\}", lambda m: values.get(m.group(1), "x"), path)


async def test_every_other_route_is_closed(workspaces, client, env):
    """A route not listed for the users of workspaces refuses them, mario
    being an admin there: a route added later is closed until listed."""
    checked = 0
    for route in client.app.routes:
        if not isinstance(route, APIRoute) or route.path in WORKSPACE_ROUTES:
            continue
        if route.path.startswith("/x/") and "{server}" in route.path and "{role}" in route.path:
            continue
        url = _sample(route.path)
        if "GET" in route.methods:
            resp = await client.get(url, headers=basic("mario"))
        else:
            method = sorted(route.methods)[0]
            resp = await client.request(method, url, headers=post_as("mario"), json={})
        assert resp.status_code == 403, (route.path, resp.status_code)
        assert resp.json()["detail"] == "Not open to the users of workspaces", route.path
        checked += 1
    assert checked > 60


def test_websockets_closed(env, workspaces):
    app = create_app(env["settings"])
    sockets = [r.path for r in app.routes if isinstance(r, APIWebSocketRoute)]
    assert sockets and not set(sockets) & WORKSPACE_ROUTES
    with TestClient(app) as c:
        cookie = app.state.sessions.create("mario", env["settings"].users["mario"])
        for path in sockets:
            with pytest.raises(WebSocketDisconnect) as refused:
                with c.websocket_connect(_sample(path), headers={"cookie": f"{COOKIE}={cookie}",
                                                                  "origin": ORIGIN}) as ws:
                    ws.receive()
            assert refused.value.code == 1008, path


async def test_workspace_admin_manages_its_users(workspaces, client, env):
    settings = env["settings"]
    url = "/api/workspaces/acme/members/"
    # a new user: of workspaces only, in acme
    resp = await client.post(url + "save", headers=post_as("mario"),
                             json={"name": "nina", "role": "developer", "password": "nina-pass-1", "new": True})
    assert resp.status_code == 200, resp.text
    assert settings.user_role("nina") == "workspace" and settings.workspaces["acme"].members["nina"] == "developer"
    assert yaml.safe_load(settings.users_file.read_text())["users"]["nina"]["role"] == "workspace"
    assert load_workspaces(settings.workspaces_file)["acme"].members["nina"] == "developer"
    nina = {"Authorization": "Basic " + base64.b64encode(b"nina:nina-pass-1").decode()}
    assert [s["name"] for s in (await client.get("/api/servers", headers=nina)).json()] == ["srv"]
    # its role and password; never its own role
    assert (await client.post(url + "save", headers=post_as("mario"),
                              json={"name": "nina", "role": "user", "password": "nina-pass-2"})).status_code == 200
    assert settings.workspaces["acme"].members["nina"] == "user"
    assert (await client.get("/api/servers", headers=nina)).status_code == 401
    resp = await client.post(url + "save", headers=post_as("mario"), json={"name": "mario", "role": "user"})
    assert resp.status_code == 400 and "own role" in resp.json()["error"]
    # not a user of acme; a name taken; a short password; luca is no admin there
    resp = await client.post(url + "save", headers=post_as("mario"), json={"name": "eva", "role": "admin"})
    assert resp.status_code == 404
    resp = await client.post(url + "save", headers=post_as("mario"),
                             json={"name": "eva", "role": "user", "password": "long-enough", "new": True})
    assert resp.status_code == 400 and "already exists" in resp.json()["error"]
    resp = await client.post(url + "save", headers=post_as("mario"),
                             json={"name": "ugo", "role": "user", "password": "short", "new": True})
    assert resp.status_code == 400 and "at least" in resp.json()["error"]
    assert (await client.post(url + "save", headers=post_as("luca"),
                              json={"name": "ugo", "role": "user", "password": "long-enough", "new": True})
            ).status_code == 403
    assert (await client.get("/workspaces/acme", headers=basic("luca"))).status_code == 403
    assert (await client.get("/workspaces/beta", headers=basic("mario"))).status_code == 403
    assert "nina" in (await client.get("/workspaces/acme", headers=basic("mario"))).text
    # a user of two workspaces: its password is not acme's to change, and removing it keeps it
    settings.workspaces["beta"].members["luca"] = "user"
    resp = await client.post(url + "save", headers=post_as("mario"),
                             json={"name": "luca", "role": "user", "password": "long-enough"})
    assert resp.status_code == 400 and "other workspaces" in resp.json()["error"]
    resp = await client.post(url + "delete", headers=post_as("mario"), json={"name": "luca"})
    assert resp.json() == {"ok": True, "deleted": False} and "luca" in settings.users
    # a user of acme only is deleted with it; never oneself
    resp = await client.post(url + "delete", headers=post_as("mario"), json={"name": "nina"})
    assert resp.json() == {"ok": True, "deleted": True} and "nina" not in settings.users
    resp = await client.post(url + "delete", headers=post_as("mario"), json={"name": "mario"})
    assert resp.status_code == 400
    # the machine's admin manages them too
    assert (await client.get("/workspaces/beta", headers={"Authorization": AUTH})).status_code == 200


async def test_workspaces_page_and_api(workspaces, client, env):
    settings = env["settings"]
    page = (await client.get("/workspaces", headers={"Authorization": AUTH})).text
    assert "acme.example.com" in page
    # how to add a storage: the main configuration, the folders kept, dpkg-reconfigure
    assert "Add a storage" in page and "/etc/omniacli/omniacli.yaml" in page and "dpkg-reconfigure omniacli" in page
    assert (await client.get("/workspaces", headers=basic("mario"))).status_code == 403
    resp = await client.post("/api/workspaces/save", headers=POST,
                             json={"name": "gamma", "new": True, "label": "Gamma", "servers": ["srv"]})
    assert resp.status_code == 400 and "in two workspaces" in resp.json()["error"]
    for body, message in (({"servers": ["nope"]}, "No server nope"), ({"members": {"ghost": "user"}}, "No user ghost"),
                          ({"domain": "acme.example.com"}, "in two workspaces")):
        resp = await client.post("/api/workspaces/save", headers=POST, json={"name": "gamma", "new": True, **body})
        assert resp.status_code == 400 and message in resp.json()["error"], body
    resp = await client.post("/api/workspaces/save", headers=POST,
                             json={"name": "gamma", "new": True, "members": {"zoe": "developer"},
                                   "limits": {"disk_gb": "50"}})
    assert resp.status_code == 200, resp.text
    assert load_workspaces(settings.workspaces_file)["gamma"].limits == {"disk_gb": 50}
    resp = await client.post("/api/workspaces/save", headers=POST, json={"name": "gamma", "new": True})
    assert resp.status_code == 400 and "already exists" in resp.json()["error"]
    assert (await client.post("/api/workspaces/delete", headers=POST, json={"name": "gamma"})).json() == {"ok": True}
    assert "gamma" not in settings.workspaces
    assert (await client.post("/api/workspaces/save", headers=post_as("mario"), json={"name": "x"})).status_code == 403


GB = 1024 ** 3


def space_of(free_gb, images, device=1, root="/s", more=()):
    """A space answer of the root helper: one root, images {name: (size, used)} in GB."""
    return {"roots": [{"root": root, "device": device, "total": 500 * GB, "free": int(free_gb * GB),
                       "images": {n: {"size": int(s * GB), "used": int(u * GB)} for n, (s, u) in images.items()}},
                      *more]}


def test_room_of_a_disk():
    """Two workspaces of 100 GB taking 20 each, 160 GB free: a third may have
    nothing without force, 160 forced; a disk is never made smaller."""
    from omniacli import workspaceops

    workspaces = {n: Workspace(n, storage="/s", limits={"disk_gb": 100}) for n in ("a", "b")}
    found = space_of(160, {"a": (100, 20), "b": (100, 20)})
    new = workspaceops.room(found, workspaces, "/s", None)
    assert (new["allowed"], new["physical"], new["promised"], new["used"], new["reserved"]) == (
        0, 160 * GB, 200 * GB, 40 * GB, 160 * GB)
    c = Workspace("c", storage="/s", limits={"disk_gb": 100})
    everyone = {**workspaces, "c": c}
    assert "promised to other workspaces" in workspaceops.disk_problem(found, everyone, c, force=False)
    assert workspaceops.disk_problem(found, everyone, c, force=True) is None
    c.limits["disk_gb"] = 170
    assert "do not fit" in workspaceops.disk_problem(found, everyone, c, force=True)
    # a's own: what it takes counts as its own room; growing it takes from b only
    a = workspaces["a"]
    assert workspaceops.room(found, workspaces, "/s", "a")["allowed"] == (160 + 20 - 80) * GB
    a.limits["disk_gb"] = 100
    assert workspaceops.disk_problem(found, workspaces, a, force=False) is None
    a.limits["disk_gb"] = 50
    assert "not made smaller" in workspaceops.disk_problem(found, workspaces, a, force=True)
    # a limit higher than the image (grown at the next instance) is promised
    workspaces["b"].limits["disk_gb"] = 150
    assert workspaceops.room(found, workspaces, "/s", None)["reserved"] == (80 + 130) * GB
    # an image no workspace names any more still counts; another real disk does not
    found = space_of(100, {"old": (30, 10)}, more=[{"root": "/t", "device": 1, "total": 500 * GB, "free": 100 * GB,
                                                   "images": {"x": {"size": 50 * GB, "used": 0}}},
                                                  {"root": "/u", "device": 2, "total": 500 * GB, "free": 100 * GB,
                                                   "images": {"y": {"size": 50 * GB, "used": 0}}}])
    assert workspaceops.room(found, {}, "/s", None)["allowed"] == (100 - 20 - 50) * GB
    assert workspaceops.room(found, {}, "/u", None)["allowed"] == 50 * GB
    # unknown or missing storage, or the helper not answering: only forced
    d = Workspace("d", storage="/v", limits={"disk_gb": 1})
    assert workspaceops.room(found, {}, "/v", None) is None
    assert "force" in workspaceops.disk_problem(found, {}, d, force=False)
    assert workspaceops.disk_problem(found, {}, d, force=True) is None
    assert "cannot be read" in workspaceops.disk_problem(None, {}, d, force=False)
    assert workspaceops.disk_problem(None, {}, Workspace("e", storage="/v"), force=False) is None


async def test_save_checks_the_room_of_the_disk(workspaces, client, env, monkeypatch):
    from omniacli import workspaceops

    settings = env["settings"]
    settings.storage_roots = {"main": "/s"}
    answers = []

    async def space():
        answers.append(1)
        return space_of(160, {"acme": (100, 20), "beta": (100, 20)}, root="main")
    monkeypatch.setattr(workspaceops, "space", space)
    settings.workspaces["acme"].storage = settings.workspaces["beta"].storage = "main"
    settings.workspaces["acme"].limits = {"disk_gb": 100}
    settings.workspaces["beta"].limits = {"disk_gb": 100}
    body = {"name": "gamma", "new": True, "storage": "main", "limits": {"disk_gb": "100"}}
    resp = await client.post("/api/workspaces/save", headers=POST, json=body)
    assert resp.status_code == 400 and "force it" in resp.json()["error"]
    resp = await client.post("/api/workspaces/save", headers=POST, json={**body, "limits": {"disk_gb": "170"},
                                                                         "force_disk": True})
    assert resp.status_code == 400 and "do not fit" in resp.json()["error"]
    resp = await client.post("/api/workspaces/save", headers=POST, json={**body, "force_disk": True})
    assert resp.status_code == 200, resp.text
    # the disk limit unchanged: no question to the helper
    count = len(answers)
    resp = await client.post("/api/workspaces/save", headers=POST, json={**body, "new": False, "label": "G"})
    assert resp.status_code == 200 and len(answers) == count
    resp = await client.get("/api/workspaces/space", headers={"Authorization": AUTH})
    rows = resp.json()["roots"]["main"]
    assert rows[""]["physical"] == 160 * GB and rows["acme"]["own_used"] == 20 * GB
    assert (await client.get("/api/workspaces/space", headers=basic("mario"))).status_code == 403
    # sudo refuses the helper: the admin is told how to allow it; the helper's own error is told as it is
    for said, hinted in (("sudo: a password is required", True), ("workspace-helper: cannot read x", False)):
        async def refused(said=said):
            raise workspaceops.SpaceError(said)
        monkeypatch.setattr(workspaceops, "space", refused)
        resp = await client.get("/api/workspaces/space", headers={"Authorization": AUTH})
        error = resp.json()["error"]
        assert resp.status_code == 502 and said in error and ("OMNIACLI_WORKSPACES=1" in error) == hinted


async def test_a_storage_taken_out_of_the_configuration(workspaces, client, env, monkeypatch):
    """OmniaCLI starts; the workspace says it cannot be used, creates no
    instance, and is fixed by picking a storage that is listed."""
    from pathlib import Path

    from omniacli import stacktemplates, workspaceops
    # the repository's template, not whatever the machine has installed
    template = stacktemplates.load_template(Path(__file__).parent.parent / "templates" / "odooplm-20")
    monkeypatch.setattr(workspaceops, "templates", lambda: {template.name: template})
    settings = env["settings"]
    settings.storage_roots = {"default": "/srv/omniacli/default_workspace"}
    acme = settings.workspaces["acme"]
    acme.storage, acme.limits = "gone", {"disk_gb": 10}
    assert "gone" in settings.storage_problem(acme) and settings.storage_problem(settings.workspaces["beta"]) is None
    page = (await client.get("/workspaces/acme", headers=basic("mario"))).text
    assert "This workspace cannot be used" in page and "storage gone" in page
    resp = await client.post("/api/workspaces/acme/instances/create", headers=post_as("mario"),
                             json={"instance": "main", "template": "odooplm-20"})
    assert resp.status_code == 400 and "cannot be used" in resp.json()["error"], resp.text
    # another workspace is saved as before: acme's storage stops only acme
    resp = await client.post("/api/workspaces/save", headers=POST,
                             json={"name": "beta", "label": "Beta", "members": {"eva": "developer"}})
    assert resp.status_code == 200, resp.text
    assert "cannot be used" in (await client.get("/workspaces", headers={"Authorization": AUTH})).text
    body = {"name": "acme", "label": "ACME", "domain": "acme.example.com", "servers": ["srv"],
            "members": {"mario": "admin", "luca": "user"}, "limits": {"disk_gb": "10"}}
    resp = await client.post("/api/workspaces/save", headers=POST, json={**body, "storage": "gone"})
    assert resp.status_code == 400 and "pick one of them" in resp.json()["error"]
    from omniacli import workspaceops

    async def space():
        return {"roots": [{"root": "default", "folder": "/srv/omniacli/default_workspace", "device": 1, "total": 100 * GB,
                           "free": 50 * GB, "images": {}}]}
    monkeypatch.setattr(workspaceops, "space", space)
    resp = await client.post("/api/workspaces/save", headers=POST, json={**body, "storage": "default"})
    assert resp.status_code == 200, resp.text
    assert settings.storage_problem(settings.workspaces["acme"]) is None
    # the storages of before (a list of folders): OmniaCLI starts, no workspace with a storage can be used
    settings.storage_roots, settings.storage_error = {}, "workspaces.storage is a list of folders: give each a name"
    assert "give each a name" in settings.storage_problem(settings.workspaces["acme"])
    page = (await client.get("/workspaces", headers={"Authorization": AUTH})).text
    assert "No workspace can be used: workspaces.storage is a list of folders" in page


async def test_cpu_and_memory_applied_when_changed(workspaces, client, env, monkeypatch):
    """The machine's admins change the CPU or memory of a workspace with
    instances: a job writes its slice again; other changes do not."""
    from omniacli import workspaceops

    settings = env["settings"]
    one = {k: v for k, v in server_to_dict(settings.servers["srv"]).items() if k != "production"}
    resp = await client.post("/api/servers/save", headers=POST, json={
        "original": None, "name": "acme-main", "server": one})
    assert resp.status_code == 200, resp.text
    applied = []

    async def apply_limits(job, ws):
        applied.append(dict(ws.limits))
        return {}
    monkeypatch.setattr(workspaceops, "apply_limits", apply_limits)
    body = {"name": "acme", "label": "ACME", "domain": "acme.example.com", "servers": ["srv", "acme-main"],
            "members": {"mario": "admin", "luca": "user"}}
    resp = await client.post("/api/workspaces/save", headers=POST,
                             json={**body, "limits": {"cpus": "2", "memory_gb": "4"}})
    assert resp.status_code == 200, resp.text
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success" and applied == [{"cpus": 2, "memory_gb": 4}]
    resp = await client.post("/api/workspaces/save", headers=POST,
                             json={**body, "label": "Acme", "limits": {"cpus": "2", "memory_gb": "4"}})
    assert resp.json() == {"ok": True} and len(applied) == 1
    resp = await client.post("/api/workspaces/save", headers=POST, json={**body, "limits": {"cpus": "2"}})
    await wait_job(client, resp.json()["job"])
    assert applied[-1] == {"cpus": 2}


async def test_servers_keep_or_leave_their_workspace(workspaces, client, env):
    settings = env["settings"]
    server = server_to_dict(settings.servers["srv"])
    # renamed: still in acme
    resp = await client.post("/api/servers/save", headers=POST, json={"original": "srv", "name": "first", "server": server})
    assert resp.status_code == 200, resp.text
    assert settings.workspaces["acme"].servers == ["first"]
    # a server saved again under its name stays where it is
    resp = await client.post("/api/servers/save", headers=POST, json={"original": "first", "name": "first", "server": server})
    assert resp.status_code == 200 and settings.workspaces["acme"].servers == ["first"]
    # deleted: out of acme, so a new server of that name is in no workspace
    assert (await client.post("/api/servers/delete", headers=POST, json={"name": "first"})).status_code == 200
    assert settings.workspaces["acme"].servers == []
    # a leftover name in a workspace is not inherited by a new server
    settings.workspaces["beta"].servers.append("ghost")
    one = {k: v for k, v in server.items() if k != "production"}
    resp = await client.post("/api/servers/save", headers=POST, json={"original": None, "name": "ghost", "server": one})
    assert resp.status_code == 200 and settings.workspaces["beta"].servers == []
    assert load_workspaces(settings.workspaces_file)["beta"].servers == []


async def test_account_page_names_the_workspaces(workspaces, client, env):
    page = (await client.get("/account", headers=basic("mario"))).text
    assert "<strong>workspace</strong>" in page and "<strong>acme</strong> (admin)" in page
    assert "<strong>admin</strong>" in (await client.get("/account", headers={"Authorization": AUTH})).text


async def test_create_and_remove_an_instance(workspaces, client, env, monkeypatch, tmp_path):
    from pathlib import Path

    from omniacli import stacktemplates, workspaceops
    from omniacli.jobs import JobFailed

    settings = env["settings"]
    template = stacktemplates.load_template(Path(__file__).parent.parent / "templates" / "odooplm-20")
    monkeypatch.setattr(workspaceops, "templates", lambda: {template.name: template})
    asked = []

    async def create_instance(job, ws, instance, tpl, values, demo=None, logs_dir=None, git_options=()):
        asked.append((ws.name, instance, tpl.name, values) + ((demo,) if demo else ()))
        if instance == "broken":
            raise JobFailed("the helper failed")
        folder = tmp_path / "storage" / ws.name / instance
        roles = (("test", 20004),) if demo else (("production", 20000), ("test", 20002))
        return {"type": "docker", **({"stage": "demo", "demo": demo.to_dict()} if demo else {}), **{role: {
            "database": instance, "odoo_service": "odoo", "db_service": "db", "http_port": port,
            "update_modules": True, "restart": {"type": "compose", "service": str(folder / role), "sudo": True},
            "repositories": []} for role, port in roles}}
    removed = []

    async def remove_instance(job, ws, instance):
        removed.append((ws.name, instance))
    published = []

    async def publish(job, ws):
        published.append(list(ws.servers))
        return {}
    monkeypatch.setattr(workspaceops, "create_instance", create_instance)
    monkeypatch.setattr(workspaceops, "remove_instance", remove_instance)
    monkeypatch.setattr(workspaceops, "publish", publish)
    url = "/api/workspaces/acme/instances/"

    async def check_job(job_id, status):
        for user in ("mario", "luca"):
            resp = await client.get(f"/api/jobs/{job_id}", headers=basic(user))
            assert resp.status_code == 200 and resp.json()["status"] == status, (user, resp.text)
            assert (await client.get(f"/jobs/{job_id}", headers=basic(user))).status_code == 200
            assert job_id in [j["id"] for j in (await client.get("/api/jobs", headers=basic(user))).json()["jobs"]]
        assert (await client.get(f"/api/jobs/{job_id}", headers=basic("eva"))).status_code == 403
        assert job_id not in [j["id"] for j in (await client.get("/api/jobs", headers=basic("eva"))).json()["jobs"]]
    # the workspace needs its storage and disk limit
    resp = await client.post(url + "create", headers=post_as("mario"), json={"instance": "main", "template": "odooplm-20"})
    assert resp.status_code == 400 and "no storage" in resp.json()["error"]
    settings.storage_roots = (str(tmp_path / "storage"),)
    settings.workspaces["acme"].storage = str(tmp_path / "storage")
    settings.workspaces["acme"].limits = {"disk_gb": 10, "instances": 2}
    page = (await client.get("/workspaces/acme", headers=basic("mario"))).text
    assert "OdooPLM 20" in page and 'id="create-instance"' in page
    for body, message in (({"instance": "Main", "template": "odooplm-20"}, "lower case"),
                          ({"instance": "main", "template": "nope"}, "No template"),
                          ({"instance": "main", "template": "odooplm-20", "values": {"IMAGE": "evil"}}, "not one of")):
        resp = await client.post(url + "create", headers=post_as("mario"), json=body)
        assert resp.status_code == 400 and message in resp.json()["error"], body
    # a user of acme who is no admin there, a user of beta: refused
    assert (await client.post(url + "create", headers=post_as("luca"), json={})).status_code == 403
    assert (await client.post(url + "create", headers=post_as("eva"), json={})).status_code == 403
    resp = await client.post(url + "create", headers=post_as("mario"),
                             json={"instance": "main", "template": "odooplm-20", "values": {"INIT_LANG": "it_IT"}})
    assert resp.status_code == 200, resp.text
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success", job["lines"]
    assert asked[-1] == ("acme", "main", "odooplm-20", {"IMAGE": "ghcr.io/omniagit/odooplm:20.0",
                                                        "INIT_MODULES": "plm", "INIT_LANG": "it_IT"})
    assert settings.servers["acme-main"].active and settings.servers["acme-main"].type == "docker"
    assert settings.workspaces["acme"].servers == ["srv", "acme-main"]
    # acme has a domain: its names published with the new instance
    assert published == [["srv", "acme-main"]]
    assert "acme-main" in [s["name"] for s in (await client.get("/api/servers", headers=basic("luca"))).json()]
    assert (await client.get("/servers/acme-main", headers=basic("eva"))).status_code == 403
    # its job was seen in acme while it ran
    assert job["id"] in [j["id"] for j in (await client.get("/api/jobs", headers=basic("luca"))).json()["jobs"]]
    # the limit of instances: srv and acme-main
    resp = await client.post(url + "create", headers=post_as("mario"), json={"instance": "two", "template": "odooplm-20"})
    assert resp.status_code == 400 and "instances already" in resp.json()["error"]
    # a creation that fails leaves no server and nothing in the workspace
    settings.workspaces["acme"].limits["instances"] = 5
    resp = await client.post(url + "create", headers=post_as("mario"), json={"instance": "broken", "template": "odooplm-20"})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "failed" and "acme-broken" not in settings.servers
    assert settings.workspaces["acme"].servers == ["srv", "acme-main"]
    # its server is gone from acme, its job is still acme's: seen there, failed; not in beta
    await check_job(job["id"], "failed")
    # remove: only an instance of the workspace (srv was not made by it)
    resp = await client.post(url + "delete", headers=post_as("mario"), json={"server": "srv"})
    assert resp.status_code == 404
    resp = await client.post(url + "delete", headers=post_as("mario"), json={"server": "acme-main"})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success" and removed == [("acme", "main")]
    assert "acme-main" not in settings.servers and settings.workspaces["acme"].servers == ["srv"]
    assert published[-1] == ["srv"]
    await check_job(job["id"], "success")
    # a demo instance: its settings checked first, then its test only, a demo server
    page = (await client.get("/workspaces/acme", headers=basic("mario"))).text
    assert 'id="instance-kind-demo"' in page and 'id="new-demo-cron"' in page
    for demo, message in (({"modules": ["plm"]}, "cron"), ({"cron": "nope", "modules": ["plm"]}, "cron"),
                          ({"cron": "0 3 * * 1", "modules": ["plm;x"]}, "module")):
        resp = await client.post(url + "create", headers=post_as("mario"),
                                 json={"instance": "shop", "template": "odooplm-20", "demo": demo})
        assert resp.status_code == 400 and message in resp.json()["error"], (demo, resp.text)
    resp = await client.post(url + "create", headers=post_as("mario"), json={
        "instance": "shop", "template": "odooplm-20",
        "demo": {"cron": "0 3 * * 1", "modules": ["plm", "contacts"], "demo_data": True, "language": "it_IT"}})
    assert resp.status_code == 200, resp.text
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success", job["lines"]
    assert job["instances"] == ["acme-shop/test"]
    assert list(asked[-1][-1].modules) == ["plm", "contacts"] and asked[-1][-1].language == "it_IT"
    shop = settings.servers["acme-shop"]
    assert (shop.stage, shop.production, shop.demo.cron, shop.demo.demo_data) == ("demo", None, "0 3 * * 1", True)
    page = (await client.get("/workspaces/acme", headers=basic("mario"))).text
    assert "demo, made again at" in page
    # the names: its test on the production's names
    names = {(s["instance"], s["role"]): s["names"] for s in web_names(
        "acme.it", {"shop": ("test",), "main": ("production", "test")})}
    assert names == {("shop", "test"): ["shop.acme.it"], ("main", "production"): ["main.acme.it"],
                     ("main", "test"): ["main.test.acme.it"]}
    # a role it has not: refused; removed as the others, its test only
    resp = await client.post("/api/workspaces/acme/parameters/save", headers=post_as("mario"),
                             json={"server": "acme-shop", "role": "production", "parameters": {}})
    assert resp.status_code == 400 and "The role is test" in resp.json()["error"]
    resp = await client.post(url + "delete", headers=post_as("mario"), json={"server": "acme-shop"})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success" and job["instances"] == ["acme-shop/test"]
    assert "acme-shop" not in settings.servers


@pytest.fixture
def creations(workspaces, monkeypatch, tmp_path):
    """acme may create instances of odooplm-20-cad; create_instance is a
    stand-in: it fails with outcome["error"], waits on outcome["wait"]."""
    from pathlib import Path

    from omniacli import stacktemplates, workspaceops
    from omniacli.jobs import JobFailed

    template = stacktemplates.load_template(Path(__file__).parent.parent / "templates" / "odooplm-20-cad")
    outcome = {"templates": {template.name: template}, "error": "git exited with code 128", "wait": None, "asked": []}

    async def create_instance(job, ws, instance, tpl, values, demo=None, logs_dir=None, git_options=()):
        outcome["asked"].append((instance, tpl.name, values, demo.to_dict() if demo else None))
        if outcome["wait"] is not None:
            await outcome["wait"].wait()
        if outcome["error"]:
            raise JobFailed(outcome["error"])
        role = {"database": instance, "odoo_service": "odoo", "db_service": "db", "http_port": 20004,
                "restart": {"type": "compose", "service": str(tmp_path / instance), "sudo": True}, "repositories": []}
        return {"type": "docker", "stage": "demo", "demo": demo.to_dict(), "test": role}

    async def publish(job, ws):
        return {}
    monkeypatch.setattr(workspaceops, "templates", lambda: outcome["templates"])
    monkeypatch.setattr(workspaceops, "create_instance", create_instance)
    monkeypatch.setattr(workspaceops, "publish", publish)
    workspaces.storage_roots = (str(tmp_path / "storage"),)
    workspaces.workspaces["acme"].storage = str(tmp_path / "storage")
    workspaces.workspaces["acme"].limits = {"disk_gb": 10, "instances": 2}
    outcome["settings"] = workspaces
    return outcome


INSTANCES = "/api/workspaces/acme/instances/"
DEMO = {"cron": "0 3 * * 0", "modules": ["plm", "contacts"], "demo_data": True, "language": "it_IT"}
ASKED = {"instance": "v20", "template": "odooplm-20-cad", "values": {"CAD_CPUS": "2", "CAD_MEMORY": "4g"}, "demo": DEMO}


async def ask(client, body, user="mario"):
    return await client.post(INSTANCES + "create", headers=post_as(user), json=body)


async def test_an_instance_not_created_keeps_its_values(creations, client):
    settings = creations["settings"]
    resp = await ask(client, ASKED)
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "failed" and any("is kept" in line for line in job["lines"])
    ws = settings.workspaces["acme"]
    kept = ws.not_created["v20"]
    assert (kept["template"], kept["demo"], kept["error"], kept["job"]) == (
        "odooplm-20-cad", DEMO, "git exited with code 128", job["id"])
    assert kept["values"]["CAD_CPUS"] == "2" and kept["values"]["CAD_MEMORY"] == "4g"
    # on the file too; no server, no name published, none of the limit's instances
    assert load_workspaces(settings.workspaces_file)["acme"].not_created == ws.not_created
    assert ws.servers == ["srv"] and "acme-v20" not in settings.servers
    page = (await client.get("/workspaces/acme", headers=basic("mario"))).text
    assert 'data-not-created="v20"' in page and "not created</span>" in page and "git exited with code 128" in page
    assert 'data-edit-instance="v20"' in page and f"/jobs/{job['id']}" in page and "v20.acme.example.com" not in page
    # the machine's admins save the workspace, its admins its names: still kept
    resp = await client.post("/api/workspaces/save", headers=POST, json={
        "name": "acme", "label": "A", "domain": "acme.example.com", "servers": ["srv"],
        "storage": ws.storage, "limits": ws.limits, "members": {"mario": "admin", "luca": "user"}})
    assert resp.status_code == 200, resp.text
    resp = await client.post("/api/workspaces/acme/web/save", headers=post_as("mario"), json={"certificate": "letsencrypt"})
    assert resp.status_code == 200 and "v20" in settings.workspaces["acme"].not_created
    # again with the same values, now it works: an instance as the others
    creations["error"] = ""
    resp = await ask(client, {"instance": "v20", "again": True})
    assert (await wait_job(client, resp.json()["job"]))["status"] == "success"
    assert creations["asked"][0] == creations["asked"][1]
    ws = settings.workspaces["acme"]
    assert ws.not_created == {} and ws.servers == ["srv", "acme-v20"] and settings.servers["acme-v20"].active
    assert 'data-not-created' not in (await client.get("/workspaces/acme", headers=basic("mario"))).text.split("<script>")[0]
    assert (await ask(client, {"instance": "v20", "again": True})).status_code == 404


async def test_an_instance_not_created_changed_or_removed(creations, client):
    settings = creations["settings"]
    await wait_job(client, (await ask(client, ASKED)).json()["job"])
    # changed, its name too: the old one is not kept beside it
    resp = await ask(client, {**ASKED, "instance": "shop", "replaces": "v20", "values": {"CAD_CPUS": "3"}})
    await wait_job(client, resp.json()["job"])
    assert list(settings.workspaces["acme"].not_created) == ["shop"]
    assert creations["asked"][-1][2]["CAD_CPUS"] == "3"
    # a refused change leaves what was kept
    resp = await ask(client, {**ASKED, "instance": "shop", "replaces": "shop", "demo": {**DEMO, "cron": "nope"}})
    assert resp.status_code == 400 and "cron" in resp.json()["error"]
    assert settings.workspaces["acme"].not_created["shop"]["values"]["CAD_CPUS"] == "3"
    # its template is not installed any more: said, still kept
    creations["templates"] = {}
    resp = await ask(client, {"instance": "shop", "again": True})
    assert resp.status_code == 400 and "No template" in resp.json()["error"]
    # only the workspace's admins
    for user in ("luca", "eva"):
        assert (await ask(client, {"instance": "shop", "again": True}, user)).status_code == 403
        resp = await client.post(INSTANCES + "not-created/remove", headers=post_as(user), json={"instance": "shop"})
        assert resp.status_code == 403
    resp = await client.post(INSTANCES + "not-created/remove", headers=post_as("mario"), json={"instance": "shop"})
    assert resp.status_code == 200 and settings.workspaces["acme"].not_created == {}
    resp = await client.post(INSTANCES + "not-created/remove", headers=post_as("mario"), json={"instance": "shop"})
    assert resp.status_code == 404


async def test_an_instance_being_created_then_stopped(creations, client):
    import asyncio
    settings = creations["settings"]
    creations["wait"] = asyncio.Event()
    job = (await ask(client, ASKED)).json()["job"]
    await asyncio.sleep(0.05)
    page = (await client.get("/workspaces/acme", headers=basic("mario"))).text
    assert "being created</span>" in page and 'data-edit-instance="v20"' not in page
    # not twice, nor forgotten, while it runs
    for body in (ASKED, {"instance": "v20", "again": True}, {**ASKED, "instance": "shop", "replaces": "v20"}):
        resp = await ask(client, body)
        assert resp.status_code == 400 and "being created" in resp.json()["error"], resp.text
    resp = await client.post(INSTANCES + "not-created/remove", headers=post_as("mario"), json={"instance": "v20"})
    assert resp.status_code == 400 and "being created" in resp.json()["error"]
    resp = await client.post(f"/jobs/{job}/stop", headers=POST)
    assert resp.status_code < 400, resp.text
    assert (await wait_job(client, job))["status"] == "stopped"
    assert settings.workspaces["acme"].servers == ["srv"]
    page = (await client.get("/workspaces/acme", headers=basic("mario"))).text
    assert "stopped by" in page and 'data-edit-instance="v20"' in page
    creations["wait"], creations["error"] = None, ""
    job = (await ask(client, {"instance": "v20", "again": True})).json()["job"]
    assert (await wait_job(client, job))["status"] == "success"


async def test_omniacli_stopped_while_an_instance_was_created(creations, client, monkeypatch):
    """The workspaces file as such a stop leaves it: the name in the
    workspace, no server, a job that is not there any more."""
    from omniacli import workspaceops
    settings = creations["settings"]
    acme = settings.workspaces["acme"]
    acme.servers.append("acme-v20")
    acme.not_created = {"v20": {"template": "odooplm-20-cad", "values": {"CAD_CPUS": "2"}, "demo": DEMO,
                                "job": "gone", "error": ""}}
    save_workspaces(settings.workspaces_file, settings.workspaces)
    settings.workspaces = load_workspaces(settings.workspaces_file)
    page = (await client.get("/workspaces/acme", headers=basic("mario"))).text
    assert "OmniaCLI was stopped before the creation finished" in page
    # its files are still on the disk: never removed by the way
    left = [{"instance": "v20", "server": "acme-v20", "roles": ["test"]}]
    monkeypatch.setattr(workspaceops, "left_on_disk", lambda ws, servers: left)
    resp = await ask(client, {"instance": "v20", "again": True})
    assert resp.status_code == 400 and "left on the disk" in resp.json()["error"]
    left.clear()
    creations["error"] = ""
    job = (await ask(client, {"instance": "v20", "again": True})).json()["job"]
    assert (await wait_job(client, job))["status"] == "success"
    assert settings.workspaces["acme"].servers == ["srv", "acme-v20"]
    assert settings.workspaces["acme"].not_created == {}


def test_not_created_that_does_not_read_is_left_out():
    found = parse_workspaces({"acme": {"not_created": {
        "v20": {"template": "t", "values": {"A": 1}}, "Bad Name": {}, "list": []}}})["acme"]
    assert found.not_created == {"v20": {"template": "t", "values": {"A": "1"}, "demo": None, "job": "", "error": ""}}
    assert parse_workspaces({"acme": {"not_created": "x"}})["acme"].to_dict().get("not_created") is None


async def test_workspaceops_create_instance(monkeypatch):
    """The job's steps: the disk, the projects, each database and start;
    the projects removed when a step fails."""
    from pathlib import Path

    from omniacli import stacktemplates, workspaceops
    from omniacli.jobs import Job, JobFailed

    template = stacktemplates.load_template(Path(__file__).parent.parent / "templates" / "odooplm-20")
    ws = Workspace("acme", storage="/srv/omniacli", limits={"disk_gb": 20, "cpus": 2})
    made = {"database": "main", "odoo_service": "odoo", "db_service": "db",
            "roles": {"production": {"folder": "/srv/omniacli/acme/main/production", "http_port": 20000},
                      "test": {"folder": "/srv/omniacli/acme/main/test", "http_port": 20002}}}
    captured, ran = [], []

    async def capture(cmd, **kw):
        captured.append(cmd)
        return 0, json.dumps(made if cmd[4] == "create" else {"unit": "x"})

    async def run(job, cmd, check=True, **kw):
        ran.append(cmd)
        if "init" in cmd and fail_init:
            raise JobFailed("init failed")
        return 0
    monkeypatch.setattr(workspaceops, "capture", capture)
    monkeypatch.setattr(workspaceops, "run", run)
    fail_init = False
    values = {"IMAGE": "img", "INIT_MODULES": "plm", "INIT_LANG": "it_IT"}
    data = await workspaceops.create_instance(Job(id="j", title="t", instances=[], source="s"), ws, "main", template, values)
    assert [c[4:7] for c in captured] == [["disk", "acme", "/srv/omniacli"], ["limits", "acme", "2"],
                                          ["create", "acme", "/srv/omniacli"]]
    assert captured[0][-1] == "20" and captured[1][-1] == "0" and json.loads(captured[2][-1]) == values
    assert ran[0][-6:] == ["/srv/omniacli/acme/main/production", "init", "odoo", "main", "plm", "it_IT"]
    assert ran[1][-2:] == ["/srv/omniacli/acme/main/production", "start"] and ran[3][-1] == "start"
    assert data["production"]["restart"] == {"type": "compose", "service": "/srv/omniacli/acme/main/production", "sudo": True}
    assert data["test"]["http_port"] == 20002
    ran.clear()
    fail_init = True
    with pytest.raises(JobFailed):
        await workspaceops.create_instance(Job(id="k", title="t", instances=[], source="s"), ws, "main", template, values)
    assert ran[-1][-4:] == ["remove", "acme", "/srv/omniacli", "main"]
    with pytest.raises(JobFailed, match="no storage"):
        await workspaceops.create_instance(Job(id="l", title="t", instances=[], source="s"),
                                           Workspace("beta"), "main", template, values)
    # a demo instance: create-demo (its test only), then the demo job makes its database
    from omniacli.config import DemoSettings
    from omniacli.docker import DockerPlugin
    made = {"database": "shop", "odoo_service": "odoo", "db_service": "db",
            "roles": {"test": {"folder": "/srv/omniacli/acme/shop/test", "http_port": 20004}}}
    captured.clear(), ran.clear()
    recreated = []

    async def recreate(self, job, instance, modules, demo_data, language):
        recreated.append((instance.key, instance.restart.service, modules, demo_data, language))
        if fail_init:
            raise JobFailed("init failed")
    monkeypatch.setattr(DockerPlugin, "recreate_database", recreate)
    monkeypatch.setattr(workspaceops, "capture", lambda cmd, **kw: capture(
        [*cmd[:4], "create" if cmd[4] == "create-demo" else cmd[4], *cmd[5:]], **kw) if cmd[4] != "create-demo"
        else _demo_made(cmd))
    asked = []

    async def _demo_made(cmd):
        asked.append(cmd)
        return 0, json.dumps(made)
    fail_init = False
    demo = DemoSettings(cron="0 3 * * 1", modules=["plm", "contacts"], demo_data=True, language="it_IT")
    data = await workspaceops.create_instance(Job(id="m", title="t", instances=[], source="s"), ws, "shop", template,
                                              values, demo)
    assert asked[0][4:7] == ["create-demo", "acme", "/srv/omniacli"]
    assert recreated == [("acme-shop/test", "/srv/omniacli/acme/shop/test", ["plm", "contacts"], True, "it_IT")]
    assert not [c for c in ran if "init" in c]
    assert data["stage"] == "demo" and "production" not in data and data["test"]["http_port"] == 20004
    assert data["demo"] == demo.to_dict()
    fail_init = True
    with pytest.raises(JobFailed):
        await workspaceops.create_instance(Job(id="n", title="t", instances=[], source="s"), ws, "shop", template,
                                           values, demo)
    assert ran[-1][-4:] == ["remove", "acme", "/srv/omniacli", "shop"]


async def test_workspaceops_create_instance_clones_the_template_repositories(monkeypatch):
    """The template's repositories cloned into each role with the
    workspace's git credentials and named in its odoo.conf, before its
    database and first start; the server has them, and the web service."""
    from pathlib import Path

    from omniacli import stacktemplates, workspaceops
    from omniacli.jobs import Job

    template = stacktemplates.load_template(Path(__file__).parent.parent / "templates" / "odooplm-20-cad")
    ws = Workspace("acme", storage="/srv/omniacli", limits={"disk_gb": 20, "cpus": 2})
    made = {"database": "main", "odoo_service": "odoo", "db_service": "db", "web_service": "web",
            "repositories": template.repositories,
            "roles": {"production": {"folder": "/srv/omniacli/acme/main/production", "http_port": 20000},
                      "test": {"folder": "/srv/omniacli/acme/main/test", "http_port": 20002}}}
    steps = []

    async def capture(cmd, **kw):
        return 0, json.dumps(made if cmd[4] == "create" else {"unit": "x"})

    async def run(job, cmd, check=True, **kw):
        steps.append(("run", cmd[-1] if "start" in cmd else "init"))
        return 0

    async def clone(job, ws_, instance, role, name, url, branch, git_options=()):
        steps.append(("clone", role, name, url, branch, git_options))

    async def write_conf(job, ws_, instance, role, repositories):
        steps.append(("conf", role, repositories))
    monkeypatch.setattr(workspaceops, "capture", capture)
    monkeypatch.setattr(workspaceops, "run", run)
    monkeypatch.setattr(workspaceops, "clone", clone)
    monkeypatch.setattr(workspaceops, "write_conf", write_conf)
    data = await workspaceops.create_instance(Job(id="j", title="t", instances=[], source="s"), ws, "main", template,
                                              template.values({}), git_options=("-c", "x"))
    url = "https://github.com/OmniaGit/odoocad.git"
    assert steps[:4] == [("clone", "production", "odoocad", url, "20.0", ("-c", "x")),
                         ("conf", "production", ["odoocad"]),
                         ("clone", "test", "odoocad", url, "20.0", ("-c", "x")), ("conf", "test", ["odoocad"])]
    assert steps[4:] == [("run", "init"), ("run", "start"), ("run", "init"), ("run", "start")]
    assert data["test"]["web_service"] == "web"
    assert data["test"]["repositories"] == [{"name": "odoocad", "path": "/srv/omniacli/acme/main/test/addons/odoocad",
                                             "branch": "20.0", "remote": "origin"}]


async def test_an_instance_left_on_disk_is_removed_from_the_page(workspaces, client, env, monkeypatch, tmp_path):
    """An instance folder with no server (a failed creation, a server deleted
    before) is shown on the workspace's page and removed from there; an
    instance cannot be deleted from the servers' configuration or renamed,
    which would leave its folder so."""
    from omniacli import workspaceops

    settings = env["settings"]
    disk = tmp_path / "disk"
    monkeypatch.setattr(workspaceops, "storage_path", lambda ws: disk)
    settings.workspaces["acme"].storage = "default"
    for instance, roles in (("main", ("production", "test")), ("20", ("test",)), ("half", ())):
        for role in ("production", "test"):
            (disk / "acme" / instance / role).mkdir(parents=True)
            if role in roles:
                (disk / "acme" / instance / role / ".env").write_text("HTTP_PORT=1\n")
    (disk / "acme" / "lost+found").mkdir()
    one = {k: v for k, v in server_to_dict(settings.servers["srv"]).items() if k != "production"}
    resp = await client.post("/api/servers/save", headers=POST, json={"original": None, "name": "acme-main", "server": one})
    assert resp.status_code == 200, resp.text
    settings.workspaces["acme"].servers.append("acme-main")
    assert workspaceops.left_on_disk(settings.workspaces["acme"], settings.servers) == [
        {"instance": "20", "server": "acme-20", "roles": ["test"]}]
    page = (await client.get("/workspaces/acme", headers=basic("mario"))).text
    assert 'data-left="20"' in page and "left on disk with no server" in page and 'data-left="main"' not in page
    removed, published = [], []

    async def remove_instance(job, ws, instance):
        removed.append(instance)

    async def publish(job, ws):
        published.append(ws.name)
        return {}
    monkeypatch.setattr(workspaceops, "remove_instance", remove_instance)
    monkeypatch.setattr(workspaceops, "publish", publish)
    url = "/api/workspaces/acme/instances/left/remove"
    # only a folder with no server; a user who is no admin of acme: refused
    for instance in ("main", "half", "lost+found", "../acme", ""):
        resp = await client.post(url, headers=post_as("mario"), json={"instance": instance})
        assert resp.status_code == 404, instance
    assert (await client.post(url, headers=post_as("luca"), json={"instance": "20"})).status_code == 403
    assert (await client.post(url, headers=post_as("eva"), json={"instance": "20"})).status_code == 403
    resp = await client.post(url, headers=post_as("mario"), json={"instance": "20"})
    assert resp.status_code == 200, resp.text
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success" and job["instances"] == ["acme-20/test"]
    assert removed == ["20"] and published == ["acme"] and "acme-main" in settings.servers
    # an instance of a workspace: not deleted from the configuration, not renamed
    resp = await client.post("/api/servers/delete", headers=POST, json={"name": "acme-main"})
    assert resp.status_code == 409 and "workspace's page" in resp.json()["error"]
    resp = await client.post("/api/servers/save", headers=POST,
                             json={"original": "acme-main", "name": "acme-other", "server": one})
    assert resp.status_code == 400 and "cannot be renamed" in resp.json()["error"]
    assert "acme-main" in settings.servers and "acme-main" in settings.workspaces["acme"].servers
    # its Remove on the page, when its folder is gone already: the server only
    from omniacli.jobs import JobFailed

    async def no_folder(job, ws, instance):
        raise JobFailed(f"workspace-helper: no instance {instance} in workspace {ws.name}")
    monkeypatch.setattr(workspaceops, "remove_instance", no_folder)
    resp = await client.post("/api/workspaces/acme/instances/delete", headers=post_as("mario"), json={"server": "acme-main"})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success" and "only the server is removed" in "\n".join(job["lines"])
    assert "acme-main" not in settings.servers
    # the disk unreadable: said on the page
    monkeypatch.setattr(workspaceops, "storage_path", lambda ws: tmp_path / "missing")
    assert "cannot be read" in (await client.get("/workspaces/acme", headers=basic("mario"))).text
