# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
import asyncio
import json

import pytest

pytest.importorskip("mcp")  # the SDK needs Python 3.10

from omniacli.mcp_server import _errors_only, _public_url  # noqa: E402

from .conftest import LINK_TOKEN, TOKEN, sh  # noqa: E402
from .test_app import AUTH, HOST, POST, client, wait_job  # noqa: E402,F401
from .test_links import as_user, mine, wait_remote_job  # noqa: E402,F401

BEARER = {"Authorization": f"Bearer {TOKEN}"}
HEADERS = {**BEARER, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


async def rpc(client, method, params=None, headers=HEADERS):
    resp = await client.post("/mcp", headers=headers, content=json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}))
    return resp


async def call(client, tool, headers=HEADERS, **arguments):
    resp = await rpc(client, "tools/call", {"name": tool, "arguments": arguments}, headers=headers)
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    if result.get("isError"):
        return {"error": result["content"][0]["text"]}
    if "structuredContent" in result:
        content = result["structuredContent"]
        return content.get("result", content) if set(content) == {"result"} else content
    return json.loads(result["content"][0]["text"])


async def test_token_required(client):
    assert (await rpc(client, "tools/list", headers={**HEADERS, "Authorization": AUTH})).status_code == 401
    assert (await rpc(client, "tools/list", headers={**HEADERS, "Authorization": "Bearer nope"})).status_code == 401
    resp = await rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "t", "version": "1"}})
    assert resp.status_code == 200 and resp.json()["result"]["serverInfo"]["name"] == "OmniaCLI"
    tools = {t["name"] for t in (await rpc(client, "tools/list")).json()["result"]["tools"]}
    assert tools == {"list_servers", "server_status", "pending_updates", "read_log", "list_jobs",
                     "get_job", "list_links", "update_test", "backup_test", "dev_setup"}
    # the token reads pages but never acts on them
    assert (await client.get("/jobs", headers=BEARER)).status_code == 200
    assert (await client.post("/servers/srv/test/pull", headers={**BEARER, "Origin": f"http://{HOST}"})).status_code == 403


async def test_monitor_and_update_test(client, env):
    servers = await call(client, "list_servers")
    assert servers[0]["name"] == "srv" and servers[0]["instances"]["test"]["database"] == "DB_test"
    status = await call(client, "server_status", server_name="srv")
    assert status["test"]["repositories"]["odoo"]["branch"] == "test" and not status["test"]["job_running"]
    log = await call(client, "read_log", server_name="srv", role="test", lines=3)
    assert log["lines"] == ["line 7", "line 8", "line 9"]

    job = await call(client, "update_test", server_name="srv", wait_seconds=30)
    assert job["status"] == "success" and job["source"] == "mcp: tester", job
    assert "restart odoo-test" in env["calls"].read_text()
    assert "restart odoo-production" not in env["calls"].read_text()
    assert (await call(client, "get_job", job_id=job["id"], tail=5))["id"] == job["id"]
    assert [j["id"] for j in await call(client, "list_jobs", server_name="srv", query="tester")] == [job["id"]]
    # production has no action, an unknown server is an error
    assert "No active server nope" in (await call(client, "update_test", server_name="nope"))["error"]


async def test_dev_setup_and_backup(client, env):
    tmp = env["tmp"]
    test = env["settings"].instance("srv", "test")
    odoo = test.repository("odoo").path
    (odoo / "sub").mkdir()
    test.options.odoo_config.write_text(
        f"[options]\naddons_path = {odoo}/sub,{test.repository('addons').path}, {tmp}/elsewhere\n"
        "admin_passwd = SECRET\ndb_password = SECRET\ndb_host = db.local\nworkers = 4\n")
    sh("git", "remote", "set-url", "origin", "https://user:SECRET@git.example.com/odoo.git", cwd=odoo)
    setup = await call(client, "dev_setup", server_name="srv")
    assert "SECRET" not in json.dumps(setup)
    repo = setup["repositories"][0]
    assert repo["url"] == "https://git.example.com/odoo.git" and repo["branch"] == "test"
    assert repo["commit"] == sh("git", "rev-parse", "HEAD", cwd=odoo)
    assert setup["addons_path"][:2] == [{"repository": "odoo", "subpath": "sub"},
                                        {"repository": "addons", "subpath": "."}]
    assert "outside_repositories" in setup["addons_path"][2]
    assert setup["odoo_conf_options"] == {"workers": "4"}

    job = await call(client, "backup_test", server_name="srv", wait_seconds=30)
    assert job["status"] == "success", job
    resp = await client.get(job["result"]["download"], headers=BEARER)
    assert resp.status_code == 200 and resp.content == b"dump\n"
    setup = await call(client, "dev_setup", server_name="srv")
    assert setup["backups"][0]["download"] == job["result"]["download"]


def test_helpers():
    assert _public_url("https://u:p@host:8443/r.git") == "https://host:8443/r.git"
    assert _public_url("git@github.com:org/r.git") == "git@github.com:org/r.git"
    lines = ["2026-10-21 05:00:00,1 9 INFO db x: ok", "2026-10-21 05:00:01,1 9 ERROR db x: bad",
             "Traceback (most recent call last):", "2026-10-21 05:00:02,1 9 INFO db x: ok again"]
    assert _errors_only(lines) == lines[1:3]


async def test_mcp_access_logged(client):
    log = client.app.state.access_log
    await rpc(client, "tools/list", headers={**HEADERS, "Authorization": "Bearer nope"})
    await call(client, "list_servers")
    entries = log.recent()
    assert entries[0]["event"] == "mcp" and entries[0]["name"] == "tester"
    assert entries[0]["detail"] == "tools/call list_servers"
    assert entries[1]["event"] == "failed" and entries[1]["kind"] == "mcp" and entries[1]["name"] == ""
    # the tool still got its arguments after the guard read the body
    page = (await client.get("/access", headers={"Authorization": AUTH})).text
    assert "tools/call list_servers" in page and "MCP call" in page


async def token_headers(client, name, role):
    from .test_app import access

    data = (await access(client, "tokens/save", {"name": name, "role": role, "new": True})).json()
    return {**HEADERS, "Authorization": f"Bearer {data['token']}"}


async def test_token_roles_choose_the_tools(client, env):
    admin = await token_headers(client, "boss", "admin")
    viewer = await token_headers(client, "viewer-bot", "user")
    tools = lambda h: rpc(client, "tools/list", headers=h)  # noqa: E731
    names = {t["name"] for t in (await tools(admin)).json()["result"]["tools"]}
    assert {"read_server", "add_draft_server", "backup", "list_backups", "update_test"} <= names
    # the default token of the tests has no role: developer, as before roles
    names = {t["name"] for t in (await tools(HEADERS)).json()["result"]["tools"]}
    assert "update_test" in names and "add_draft_server" not in names and "backup" not in names
    names = {t["name"] for t in (await tools(viewer)).json()["result"]["tools"]}
    assert "update_test" not in names and "list_servers" in names
    # a tool called anyway is refused
    assert "needs an MCP token with role admin" in (await call(client, "read_server", server_name="srv"))["error"]
    assert "role developer" in (await call(client, "update_test", headers=viewer, server_name="srv"))["error"]

    srv = await call(client, "read_server", headers=admin, server_name="srv")
    assert srv["status"] == "active" and srv["test"]["database"] == "DB_test"
    # a copy as a draft: never live until Test & activate on the web
    test = dict(srv["test"], database="DB_copy")
    added = await call(client, "add_draft_server", headers=admin, server_name="srv2", test=test)
    assert added["status"] == "draft" and "error" not in added, added
    settings = env["settings"]
    assert settings.servers["srv2"].status == "draft" and "srv2" in settings.servers_file.read_text()
    assert "already exists" in (await call(client, "add_draft_server", headers=admin, server_name="srv2",
                                           test=test))["error"]
    assert "Give production or test" in (await call(client, "add_draft_server", headers=admin,
                                                    server_name="srv3"))["error"]
    # one environment per server: a pair is refused, a test names its production
    both = await call(client, "add_draft_server", headers=admin, server_name="srv3", test=test,
                      production=dict(srv["production"]))
    assert "not both" in both["error"]
    child = await call(client, "add_draft_server", headers=admin, server_name="srv-dev",
                       test=dict(test, database="DB_dev"), stage="develop", parent="srv2")
    assert "no server srv2" not in str(child) and "production" in child["error"], child
    child = await call(client, "add_draft_server", headers=admin, server_name="srv-dev",
                       test=dict(test, database="DB_dev"), stage="develop", parent="srv")
    assert (child["stage"], child["parent"]) == ("develop", "srv") and "error" not in child, child
    listed = {s["name"]: s for s in await call(client, "list_servers")}
    assert (listed["srv"]["stage"], listed["srv"]["children"]) == ("production", ["srv-dev"])
    assert (listed["srv-dev"]["stage"], listed["srv-dev"]["parent"]) == ("develop", "srv")
    assert (listed["srv2"]["stage"], listed["srv2"]["parent"]) == ("test", None)
    status = await call(client, "server_status", server_name="srv")
    assert (status["stage"], status["children"]) == ("production", ["srv-dev"])
    # incomplete: saved, and the answer says what is missing
    half = await call(client, "add_draft_server", headers=admin, server_name="srv3", test={"database": "X"})
    assert half["status"] == "draft" and half["error"]
    assert (await call(client, "read_server", headers=admin, server_name="srv3"))["error"] == half["error"]


async def test_admin_backs_up_production_and_downloads(client, env):
    admin = await token_headers(client, "boss", "admin")
    assert "role admin" in (await call(client, "backup", server_name="srv", role="production"))["error"]
    job = await call(client, "backup", headers=admin, server_name="srv", role="production", wait_seconds=30)
    assert job["status"] == "success", job
    listed = await call(client, "list_backups", headers=admin, server_name="srv", role="production")
    assert listed[0]["download"] == job["result"]["download"]
    small = await call(client, "backup", headers=admin, server_name="srv", role="production", wait_seconds=30,
                       options={"no_filestore": True})
    assert small["status"] == "success" and small["result"]["file"].endswith("_nofilestore.zip"), small
    for bad in ({"filestore": False}, {"no_filestore": "yes"}):
        answer = await call(client, "backup", headers=admin, server_name="srv", role="production", options=bad)
        assert "backup option" in str(answer.get("error")), (bad, answer)
    resp = await client.get(listed[0]["download"], headers={"Authorization": admin["Authorization"]})
    assert resp.status_code == 200 and resp.content == b"dump\n"


async def test_admin_reaches_draft_servers(client, env):
    admin = await token_headers(client, "boss", "admin")
    env["settings"].servers["srv"].status = "draft"
    # a developer token, as before: only active servers
    assert "srv is a draft" in (await call(client, "dev_setup", server_name="srv"))["error"]
    setup = await call(client, "dev_setup", headers=admin, server_name="srv")
    assert setup["database"] == "DB_test" and setup["backups"] == []
    job = await call(client, "backup", headers=admin, server_name="srv", role="test", wait_seconds=30)
    assert job["status"] == "success", job
    listed = await call(client, "list_backups", headers=admin, server_name="srv", role="test")
    assert listed[0]["download"] == job["result"]["download"]
    resp = await client.get(listed[0]["download"], headers={"Authorization": admin["Authorization"]})
    assert resp.status_code == 200 and resp.content == b"dump\n"
    # the download of a draft's backup: admins only
    assert (await client.get(listed[0]["download"], headers=BEARER)).status_code == 404
    # still no actions on a draft
    assert "srv is a draft" in (await call(client, "update_test", headers=admin, server_name="srv"))["error"]
    # a draft saved incomplete has no instances: the answer says why
    await call(client, "add_draft_server", headers=admin, server_name="half", test={"database": "X"})
    assert "saved incomplete" in (await call(client, "backup", headers=admin, server_name="half",
                                             role="test"))["error"]


async def test_a_production_with_two_test_servers_says_which(client, env):
    from omniacli.config import parse_servers

    settings = env["settings"]
    one = {"database": "D", "odoo_config": "/x.conf", "venv_bin": "/v", "log_file": "/x.log",
           "restart": {"type": "initd", "service": "odoo-x"}, "repositories": []}
    settings.servers.update(parse_servers({
        "shop": {"production": one},
        "shop-a": {"stage": "test", "parent": "shop", "test": one},
        "shop-b": {"stage": "test", "parent": "shop", "test": one}}))
    found = await call(client, "pending_updates", server_name="shop", role="test")
    assert "shop-a, shop-b: name one of them" in found["error"], found
    settings.servers.pop("shop-b")
    found = await call(client, "pending_updates", server_name="shop", role="test")
    assert "name one of them" not in str(found)


@pytest.fixture
async def linked(mine):
    """test_links' instance with its lifespan running: /mcp needs it."""
    started, stop = asyncio.Event(), asyncio.Event()

    async def lifespan():
        async with mine.app.router.lifespan_context(mine.app):
            started.set()
            await stop.wait()
    task = asyncio.create_task(lifespan())
    await asyncio.wait({task, asyncio.ensure_future(started.wait())}, return_when=asyncio.FIRST_COMPLETED)
    if task.done():
        task.result()
    yield mine
    stop.set()
    await task


async def test_read_a_linked_instance(linked, env):
    links = {row["name"]: row for row in await call(linked, "list_links")}
    # the token is a developer here, the link a developer there
    assert links["cliente"]["role"] == "developer" and links["cliente"]["version"]
    assert "cannot connect" in links["down"]["error"]
    assert LINK_TOKEN not in json.dumps(links)

    # this instance has no server: the linked one's come only when asked
    assert await call(linked, "list_servers") == []
    servers = await call(linked, "list_servers", link="cliente")
    assert [s["name"] for s in servers] == ["srv"]
    assert servers[0]["instances"]["test"]["database"] == "DB_test"
    log = await call(linked, "read_log", server_name="srv", lines=3, link="cliente")
    assert log == {"link": "cliente", "lines": ["line 7", "line 8", "line 9"]}

    resp = await linked.post("/links/cliente/servers/srv/test/pull", headers=as_user("dev", post=True))
    job_id = resp.headers["location"].rsplit("/", 1)[1]
    await wait_remote_job(linked, job_id)
    assert await call(linked, "list_jobs") == []
    found = await call(linked, "list_jobs", link="cliente", server_name="srv", query="link omnia")
    assert [j["id"] for j in found] == [job_id]
    assert await call(linked, "list_jobs", link="cliente", query="nothing like it") == []
    job = await call(linked, "get_job", job_id=job_id, tail=1, link="cliente")
    assert job["status"] == "success" and len(job["log"]) == 1

    # only GETs, as the token's name and with its role as the cap
    asked = [r for r in linked.network.requests if r.headers.get("x-omniacli-user") == "tester"]
    assert asked and {r.method for r in asked} == {"GET"}
    assert {r.headers["x-omniacli-role-cap"] for r in asked} == {"developer"}


async def test_a_linked_log_is_read_back_past_its_first_lines(linked, env):
    log = env["settings"].instance("srv", "test").log_file
    old = "2026-12-18 15:31:49,378 7 ERROR db odoo.x: Missing model à\nTraceback\n"
    log.write_text(old + "".join(f"2026-12-18 15:32:00,{i % 1000:03d} 7 INFO db odoo: line {i}\n"
                                 for i in range(20000)))
    got = (await call(linked, "read_log", server_name="srv", lines=5000, link="cliente"))["lines"]
    assert len(got) == 5000 and got[-1].endswith("line 19999") and got[0].endswith("line 15000")
    got = (await call(linked, "read_log", server_name="srv", lines=3000, errors_only=True, link="cliente"))["lines"]
    assert got == old.splitlines()


async def test_a_link_gives_the_role_it_has(linked):
    # the lower of the two, whichever it is
    linked.app.state.settings.token_roles["tester"] = "user"
    assert (await call(linked, "list_links"))[0]["role"] == "user"
    linked.app.state.settings.token_roles["tester"] = "admin"
    assert (await call(linked, "list_links"))[0]["role"] == "developer"
    # the pages of a link stay closed to a token
    assert (await linked.get("/links/cliente/", headers=BEARER)).status_code == 403


async def test_a_linked_instance_that_cannot_be_read(linked):
    assert (await call(linked, "list_servers", link="nope"))["error"].endswith("No link nope")
    assert "cannot connect" in (await call(linked, "list_jobs", link="down"))["error"]
    assert "404" in (await call(linked, "read_log", server_name="nope", link="cliente"))["error"]
    assert "404" in (await call(linked, "get_job", job_id="../servers", link="cliente"))["error"]
    assert "not a name" in (await call(linked, "get_job", job_id="..", link="cliente"))["error"]
    # actions stay on this instance: no link argument
    tools = {t["name"]: t for t in (await rpc(linked, "tools/list")).json()["result"]["tools"]}
    assert {n for n, t in tools.items() if "link" in t["inputSchema"]["properties"]} == {
        "list_servers", "read_log", "list_jobs", "get_job"}
