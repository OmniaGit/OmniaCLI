# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Links: this instance ("mine") operating a customer's instance (the one of
conftest's env, where the link omnia is a developer), in the same process."""

import asyncio
import base64

import httpx
import pytest
import yaml

from omniacli.app import create_app
from omniacli.config import parse_settings

from .conftest import LINK_TOKEN, BasicAsSession, PASSWORD, TOKEN, USER_HASH, hash_token

HOST = "mine.test"


def basic(user):
    return "Basic " + base64.b64encode(f"{user}:{PASSWORD}".encode()).decode()


class Network(httpx.AsyncBaseTransport):
    """customer.test is the customer's app; down.test refuses connections."""

    def __init__(self, app):
        self.asgi = httpx.ASGITransport(app=app)
        self.requests = []

    async def handle_async_request(self, request):
        self.requests.append(request)
        if request.url.host == "down.test":
            raise httpx.ConnectError("connection refused", request=request)
        return await self.asgi.handle_async_request(request)


@pytest.fixture
async def mine(env, tmp_path):
    customer = create_app(env["settings"])
    conf = tmp_path / "mine"
    conf.mkdir()
    (conf / "links.yaml").write_text(yaml.safe_dump({"links": {
        "cliente": {"url": "http://customer.test", "token": LINK_TOKEN, "users": ["dev", "viewer", "other", "anna", "luca"]},
        "down": {"url": "https://down.test", "token": "whatever"},
    }}))
    settings = parse_settings({
        "auth": {
            "users": {"admin": USER_HASH, "dev": {"password": USER_HASH, "role": "developer"},
                      "viewer": {"password": USER_HASH, "role": "user"}},
            "tokens": {"tester": hash_token(TOKEN)},
        },
        "backup_dir": str(tmp_path / "my-backups"), "jobs_dir": str(tmp_path / "my-jobs"),
        "servers_file": "servers.yaml",
    }, base_dir=conf)
    network = Network(customer)
    app = create_app(settings, link_transport=network)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(app)), base_url=f"http://{HOST}") as c:
        c.app, c.customer, c.network = app, customer, network
        yield c


def as_user(user, post=False):
    headers = {"Authorization": basic(user), "Accept": "text/html"}
    if post:
        headers["Origin"] = f"http://{HOST}"
    return headers


async def wait_remote_job(client, job_id, user="admin"):
    for _ in range(200):
        resp = await client.get(f"/links/cliente/api/jobs/{job_id}", headers=as_user(user))
        data = resp.json()
        if data["status"] in ("success", "failed", "interrupted"):
            return data
        await asyncio.sleep(0.05)
    raise AssertionError("job did not finish")


async def test_proxy_asks_the_encoding_the_browser_accepts(mine):
    # the body is passed on as it comes: the other instance (or the nginx in
    # front of it) must not compress it for a client that cannot read it
    await mine.get("/links/cliente/", headers={**as_user("admin"), "Accept-Encoding": "gzip"})
    assert mine.network.requests[-1].headers["accept-encoding"] == "gzip"
    del mine.headers["accept-encoding"]
    await mine.get("/links/cliente/", headers=as_user("admin"))
    assert mine.network.requests[-1].headers["accept-encoding"] == "identity"


async def test_the_dashboard_shows_the_links_in_linked(mine):
    # Servers: this instance's only; no link is asked for its servers, so no
    # link's error shows there; each link has its row in Linked
    page = (await mine.get("/", headers=as_user("admin"))).text
    assert "cliente › srv" not in page and "data-lazy" not in page and "Link <strong>down</strong>" not in page
    # this machine's row on top; each link has its row in Linked, with the
    # same load widgets (_load.html)
    assert page.count('class="machine-row"') == 3 and page.index('data-link=""') < page.index('data-fold="servers"')
    assert page.index('data-fold="servers"') < page.index('data-fold="linked"') < page.index('data-fold="jobs"')
    for link in ("cliente", "down"):
        assert f'<a href="/links/{link}/"><strong>{link}</strong></a>' in page
        assert f'<span class="machine-row" data-link="{link}">' in page
    assert page.count('class="load-cpu"') >= 3 and page.count('class="load-net"') == 3
    # the linked rows are searched as every list (_list.html)
    # one search, under this machine's row, for Servers and Linked together
    assert 'data-list-search="servers linked"' in page and 'id="linked" data-list="linked"' in page
    assert page.index('data-link=""') < page.index('data-list-search="servers linked"') < page.index('data-fold="servers"')
    assert 'data-list-search="servers"' not in page and 'data-list-search="linked"' not in page
    page = (await mine.get("/dashboard/servers", headers=as_user("admin"))).text
    assert "cliente" not in page and "down" not in page
    # tokens do not see the links
    page = (await mine.get("/", headers={"Authorization": f"Bearer {TOKEN}"})).text
    assert "cliente" not in page and 'data-fold="linked"' not in page


async def test_proxied_pages_and_actions(mine):
    resp = await mine.get("/links/cliente", headers=as_user("admin"))
    assert resp.status_code == 307 and resp.headers["location"] == "/links/cliente/"
    page = (await mine.get("/links/cliente/servers/srv?view=both", headers=as_user("admin"))).text
    assert "Linked instance <strong>cliente</strong>" in page
    # two repositories: the pull dialog's button carries the prefixed URL
    assert '"url": "/links/cliente/servers/srv/test/pull"' in page
    # the link is a developer there: no merge even for an admin here
    assert "Merge test to production" not in page

    resp = await mine.post("/links/cliente/servers/srv/test/pull", headers=as_user("dev", post=True))
    assert resp.status_code == 303 and resp.headers["location"].startswith("/links/cliente/jobs/")
    data = await wait_remote_job(mine, resp.headers["location"].rsplit("/", 1)[1])
    assert data["status"] == "success" and data["source"] == "manual: link omnia (dev)"
    job = (await mine.get(resp.headers["location"], headers=as_user("dev"))).text
    assert "Linked instance" in job

    # without the Origin of this instance, this instance refuses the POST
    assert (await mine.post("/links/cliente/servers/srv/test/pull", headers=as_user("dev"))).status_code == 403


async def test_role_here_caps_the_link(mine):
    page = (await mine.get("/links/cliente/servers/srv?view=both", headers=as_user("viewer"))).text
    # the role user there: no actions but restart, no settings
    assert "Linked instance <strong>cliente</strong>" in page and "/pull" not in page
    assert "Settings and repositories" not in page
    resp = await mine.post("/links/cliente/servers/srv/test/pull", headers=as_user("viewer", post=True))
    assert resp.status_code == 403
    info = (await mine.get("/links/cliente/api/info", headers=as_user("viewer"))).json()
    assert info["role"] == "user" and info["caller"] == "link omnia (viewer)"


async def test_backup_download_streams_through(mine, env):
    folder = env["settings"].backup_dir / "srv" / "test"
    folder.mkdir(parents=True)
    (folder / "DB_test_1.zip").write_bytes(b"PK zip data" * 1000)
    resp = await mine.get("/links/cliente/backups/srv/test/DB_test_1.zip", headers=as_user("dev"))
    assert resp.status_code == 200 and resp.content == b"PK zip data" * 1000
    assert "DB_test_1.zip" in resp.headers["content-disposition"]
    files = (await mine.get("/links/cliente/api/servers/srv/test/backups", headers=as_user("dev"))).json()
    assert files[0]["download"] == "/links/cliente/backups/srv/test/DB_test_1.zip"
    assert (await mine.get("/links/cliente/backups/srv/test/DB_test_1.zip",
                           headers=as_user("viewer"))).status_code == 403


async def test_link_failures(mine):
    resp = await mine.get("/links/down/", headers=as_user("admin"))
    assert resp.status_code == 502 and "did not answer: cannot connect" in resp.text
    resp = await mine.get("/links/down/api/metrics", headers={"Authorization": basic("admin")})
    assert resp.status_code == 502 and resp.json()["error"].startswith("link down: cannot connect")
    assert (await mine.get("/links/nope/", headers=as_user("admin"))).status_code == 404
    # only a user who logs in here: not a token
    assert (await mine.get("/links/cliente/", headers={"Authorization": f"Bearer {TOKEN}"})).status_code == 403


async def test_links_page(mine):
    post = lambda url, body: mine.post(url, json=body, headers=as_user("admin", post=True))
    settings = mine.app.state.settings
    page = (await mine.get("/links", headers=as_user("admin"))).text
    assert "<strong><a href=\"/links/cliente/\" data-nav>cliente</a></strong>" in page and LINK_TOKEN not in page
    assert "the token travels in clear" in page  # cliente is http
    assert (await mine.get("/links", headers=as_user("dev"))).status_code == 403

    data = (await post("/api/links/cliente/test", {})).json()
    assert data["ok"] and data["role"] == "developer" and data["caller"] == "link omnia (admin)"
    assert (await post("/api/links/down/test", {})).json() == {"ok": False, "error": "cannot connect (connection refused)"}

    body = {"name": "bad", "url": "http://customer.test", "token": "wrong", "new": True}
    assert (await post("/api/links/save", body)).json() == {"ok": True}
    assert (await post("/api/links/bad/test", {})).json()["error"] == "the other instance refused the token"
    resp = await mine.get("/links/bad/", headers=as_user("admin"))
    assert resp.status_code == 502 and "refused the token" in resp.text
    assert "already exists" in (await post("/api/links/save", body)).json()["error"]
    # a blank token keeps the saved one
    assert (await post("/api/links/save", {"name": "bad", "url": "http://customer.test/", "token": ""})).json()["ok"]
    assert settings.link_targets["bad"].token == "wrong" and settings.link_targets["bad"].url == "http://customer.test"
    text = settings.links_file.read_text()
    assert "wrong" in text and settings.links_file.stat().st_mode & 0o777 == 0o600
    for bad, error in (({"url": "ftp://x"}, "url must be"), ({"name": "a b"}, "a name is"),
                       ({"ca_file": "/nonexistent.pem"}, "is not a file")):
        body = {"name": "new1", "url": "https://x.example", "token": "t", "new": True, **bad}
        assert error in (await post("/api/links/save", body)).json()["error"]
    assert (await post("/api/links/delete", {"name": "bad"})).json() == {"ok": True}
    assert "bad" not in settings.link_targets and "bad" not in settings.links_file.read_text()


async def test_groups_of_the_linked(mine):
    headers = as_user("admin", post=True)
    page = (await mine.get("/groups", headers=headers)).text
    assert 'id="links" data-list-name="links"' in page and 'data-member="cliente"' in page
    body = {"lists": {"links": [{"name": "Customers", "members": ["cli*"]}]}}
    assert (await mine.post("/api/groups/save", json=body, headers=headers)).json() == {"ok": True}
    page = (await mine.get("/", headers=headers)).text
    linked = page[page.index('data-fold="linked"'):page.index('data-fold="jobs"')]
    # cliente under Customers, down under Others
    assert linked.index("<h2>Customers") < linked.index('data-link="cliente"') < linked.index("<h2>Others")
    assert linked.index("<h2>Others") < linked.index('data-link="down"')
    # the linked instance's own page has no groups of ours
    assert "Edit groups" not in (await mine.get("/links/cliente/", headers=headers)).text


def test_describe_websocket_refusals():
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    from omniacli.links import describe_error

    def refused(code):
        return describe_error(InvalidStatus(Response(code, "", Headers())))

    # a proxy that drops the Upgrade header: the route answers 404 to plain HTTP
    assert "does not pass WebSockets on" in refused(404)
    assert "refused the token" in refused(401)
    assert refused(502) == "WebSocket refused (502)"
    # the close reason of a link's shell keeps the whole message
    assert len(f"link customer-x: {refused(404)}".encode()) <= 120


async def test_a_link_is_used_by_the_admins_and_its_users_only(mine):
    """"down" lists no user: admins only. dev is on "cliente" only: it sees
    and opens that one, not "down", by every way a user uses a link."""
    settings = mine.app.state.settings
    assert settings.link_targets["down"].users == () and "dev" in settings.link_targets["cliente"].users
    page = (await mine.get("/", headers=as_user("dev"))).text
    assert 'data-link="cliente"' in page and 'data-link="down"' not in page
    assert 'data-link="down"' in (await mine.get("/", headers=as_user("admin"))).text
    resp = await mine.get("/links/down/", headers=as_user("dev"))
    assert resp.status_code == 403 and "is not yours to use" in resp.text
    assert (await mine.get("/links/down", headers=as_user("dev"))).status_code == 403
    assert (await mine.get("/links/cliente/api/info", headers=as_user("dev"))).status_code == 200
    resp = await mine.post("/api/tunnels/open", json={"link": "down", "server": "srv", "role": "test"},
                           headers=as_user("dev", post=True))
    assert resp.status_code == 400 and "No link down" in resp.text
    # the Links page keeps who may use it
    resp = await mine.post("/api/links/save", json={"name": "down", "url": "https://down.test", "token": "",
                                                     "users": ["viewer", "viewer"]}, headers=as_user("admin", post=True))
    assert resp.status_code == 200, resp.text
    assert settings.link_targets["down"].users == ("viewer",)
    assert yaml.safe_load(settings.links_file.read_text())["links"]["down"]["users"] == ["viewer"]
    page = (await mine.get("/links", headers=as_user("admin"))).text
    assert 'aria-label="Users of down"' in page and "admins, and viewer" in page
    resp = await mine.post("/api/links/save", json={"name": "down", "url": "https://down.test", "token": "",
                                                     "users": ["a b"]}, headers=as_user("admin", post=True))
    assert resp.status_code == 400 and "a list of user names" in resp.json()["error"]


async def test_an_error_a_browser_opens_is_a_page(mine):
    """A page, a link, a form's button: the error is a page with the way back;
    the API keeps its JSON."""
    resp = await mine.get("/links/down/", headers=as_user("dev"))
    assert resp.status_code == 403 and resp.headers["content-type"].startswith("text/html")
    assert "<h1>Not allowed</h1>" in resp.text and "is not yours to use" in resp.text and ">Dashboard</a>" in resp.text
    resp = await mine.get("/servers/nothere", headers=as_user("admin"))
    assert resp.status_code == 404 and "<h1>Not found</h1>" in resp.text
    resp = await mine.get("/api/servers/nothere/checks", headers=as_user("admin"))
    assert resp.headers["content-type"].startswith("application/json")
    resp = await mine.get("/links/down/", headers={"Authorization": as_user("dev")["Authorization"]})
    assert resp.status_code == 403 and resp.json()["detail"].startswith("The link down is not yours")
    # a form's button with no fields: a page too
    resp = await mine.post("/servers/srv/test/pull", headers=as_user("viewer", post=True))
    assert resp.headers["content-type"].startswith("text/html") and resp.status_code >= 400


async def test_an_unreachable_link_answers_the_pages_at_once(mine, monkeypatch):
    """A link that could not be reached: the pages' reads of it are told at
    once for a while (not after the connect timeout each), one read tries it
    again when the wait is over, and actions are always tried."""
    from omniacli import links as links_module
    clock = [1000.0]
    monkeypatch.setattr(links_module, "_now", lambda: clock[0])
    tries = lambda: len([r for r in mine.network.requests if r.url.host == "down.test"])
    headers = {"Authorization": basic("admin")}
    resp = await mine.get("/links/down/api/metrics", headers=headers)
    assert resp.status_code == 502 and "connection refused" in resp.json()["error"] and tries() == 1
    for path in ("/links/down/api/metrics", "/links/down/api/jobs"):
        resp = await mine.get(path, headers=headers)
        assert resp.status_code == 502 and "not reachable since" in resp.json()["error"]
    assert tries() == 1
    # the Tunnels page's list of the links' servers too
    assert (await mine.get("/tunnels", headers=as_user("admin"))).status_code == 200 and tries() == 1
    # an action is tried all the same
    resp = await mine.post("/links/down/api/anything", headers={**headers, "Origin": f"http://{HOST}"})
    assert resp.status_code == 502 and tries() == 2
    # the wait over: OmniaCLI tries it by itself, the reads are still told at once
    clock[0] += links_module.DOWN_RETRY
    resp = await mine.get("/links/down/api/metrics", headers=headers)
    assert resp.status_code == 502 and "not reachable since" in resp.json()["error"]
    for _ in range(50):
        if tries() == 3:
            break
        await asyncio.sleep(0.01)
    assert tries() == 3 and mine.network.requests[-1].url.path == "/favicon.ico"
    await asyncio.sleep(0.05)
    assert (await mine.get("/links/down/api/metrics", headers=headers)).status_code == 502 and tries() == 3
    # it answers again: the next probe finds it, and the reads go through
    clients = mine.app.state.link_clients
    down = mine.app.state.settings.link_targets["down"]
    real = mine.network.handle_async_request

    async def up(request):
        mine.network.requests.append(request)
        if request.url.host == "down.test":
            return httpx.Response(200, headers={"content-type": "application/json"}, stream=httpx.ByteStream(b"{}"))
        return await real(request)
    mine.network.handle_async_request = up
    clock[0] += links_module.DOWN_RETRY
    assert clients.unreachable(down) is not None
    for _ in range(50):
        if clients.unreachable(down) is None:
            break
        await asyncio.sleep(0.01)
    assert clients.unreachable(down) is None
    assert (await mine.get("/links/down/api/metrics", headers=headers)).status_code == 200
    mine.network.handle_async_request = real
    # reachable again (its address changed): tried at once, and remembered as reachable
    mine.network.requests.clear()
    ok = mine.app.state.settings.link_targets["cliente"]
    assert (await mine.get("/links/cliente/api/servers", headers=headers)).status_code == 200
    assert mine.app.state.link_clients.unreachable(ok) is None
