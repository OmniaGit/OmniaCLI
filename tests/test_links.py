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
        # merge (07/12/2026): a link that lists nobody is every user's, as before the list; "down" lists one
        "down": {"url": "https://down.test", "token": "whatever", "users": ["viewer"]},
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
    # (a page of the machine is drawn here since AD-017 slice 5: its API passes on as it comes)
    await mine.get("/links/cliente/api/servers", headers={**as_user("admin"), "Accept-Encoding": "gzip"})
    assert mine.network.requests[-1].headers["accept-encoding"] == "gzip"
    del mine.headers["accept-encoding"]
    await mine.get("/links/cliente/api/servers", headers=as_user("admin"))
    assert mine.network.requests[-1].headers["accept-encoding"] == "identity"


async def test_the_dashboard_shows_the_links_in_linked(mine):
    # Servers: this instance's only; no link is asked for its servers, so no
    # link's error shows there; each link has its row in Linked
    page = (await mine.get("/", headers=as_user("admin"))).text
    assert "cliente › srv" not in page and "data-lazy" not in page and "Link <strong>down</strong>" not in page
    # each link has its row in Linked, under the instances, with the same
    # load widgets (_load.html); this machine's load is the bars on top
    assert page.count('class="machine-row"') == 2 and page.index('id="instances"') < page.index('data-fold="linked"')
    for link in ("cliente", "down"):
        assert f'<a href="/links/{link}/"><strong>{link}</strong></a>' in page
        assert f'<span class="machine-row" data-link="{link}">' in page
    assert page.count('class="load-cpu"') == 2 and page.count('class="load-net"') == 2
    # the linked rows are a list (_list.html); a few rows: no search, ?q= brings
    # one for the instances and Linked together
    assert 'id="linked" data-list="linked"' in page and "data-list-search=" not in page
    page = (await mine.get("/?q=cli", headers=as_user("admin"))).text
    assert page.index('data-list-search="servers linked"') < page.index('id="server-sections"') < page.index('data-fold="linked"')
    page = (await mine.get("/dashboard/servers", headers=as_user("admin"))).text
    assert "cliente" not in page and "down" not in page
    # tokens do not see the links
    page = (await mine.get("/", headers={"Authorization": f"Bearer {TOKEN}"})).text
    assert "cliente" not in page and 'data-fold="linked"' not in page


async def test_proxied_pages_and_actions(mine):
    resp = await mine.get("/links/cliente", headers=as_user("admin"))
    assert resp.status_code == 307 and resp.headers["location"] == "/links/cliente/"
    page = (await mine.get("/links/cliente/servers/srv?view=test", headers=as_user("admin"))).text
    # its pages, with the bar of this one: Servers leads back here
    assert 'class="nav-link" href="/machines"' in page and 'href="/links/cliente/"' in page
    # two repositories: the pull dialog's button carries the prefixed URL
    assert '"url": "/links/cliente/servers/srv/test/pull"' in page
    # the link is a developer there: no merge even for an admin here
    assert "Bring to production" not in page

    resp = await mine.post("/links/cliente/servers/srv/test/pull", headers=as_user("dev", post=True))
    assert resp.status_code == 303 and resp.headers["location"].startswith("/links/cliente/jobs/")
    data = await wait_remote_job(mine, resp.headers["location"].rsplit("/", 1)[1])
    assert data["status"] == "success" and data["source"] == "manual: link omnia (dev)"
    job = (await mine.get(resp.headers["location"], headers=as_user("dev"))).text
    # the menu of a developer here (no Servers: an admin's), the machine in the crumbs
    assert 'class="nav-link" href="/instances"' in job and 'href="/backups"' in job and "/links/cliente/" in job
    assert 'href="/machines"' not in job

    # without the Origin of this instance, this instance refuses the POST
    assert (await mine.post("/links/cliente/servers/srv/test/pull", headers=as_user("dev"))).status_code == 403


async def test_role_here_caps_the_link(mine):
    page = (await mine.get("/links/cliente/servers/srv?view=both", headers=as_user("viewer"))).text
    # the role user there: no actions but restart, no settings; the menu is the
    # viewer's here: Instances only
    assert 'class="nav-link" href="/instances"' in page and "/pull" not in page
    assert 'href="/settings"' not in page and 'href="/backups"' not in page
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
    # SHL-15: a refused connection says what to do; the raw text under Technical details
    assert resp.status_code == 502 and "Nothing answers at https://down.test" in resp.text and "cannot connect (connection refused)" in resp.text
    resp = await mine.get("/links/down/api/metrics", headers={"Authorization": basic("admin")})
    assert resp.status_code == 502 and resp.json()["error"].startswith("link down: cannot connect")
    assert (await mine.get("/links/nope/", headers=as_user("admin"))).status_code == 404
    # only a user who logs in here: not a token
    assert (await mine.get("/links/cliente/", headers={"Authorization": f"Bearer {TOKEN}"})).status_code == 403


async def test_links_page(mine):
    post = lambda url, body: mine.post(url, json=body, headers=as_user("admin", post=True))
    settings = mine.app.state.settings
    page = (await mine.get("/links", headers=as_user("admin"))).text
    assert "<strong><a href=\"/links/cliente/\">cliente</a></strong>" in page and LINK_TOKEN not in page
    assert "the token travels in clear" in page  # cliente is http
    # UX-007: a row a link, read; its fields in the dialog; one primary; every button says what it does
    import re
    body = re.sub(r"<script.*?</script>", "", page, flags=re.S)
    body = body[body.index('<div class="page-head">'):]
    outside = re.sub(r"<dialog.*?</dialog>", "", body, flags=re.S)
    assert len(re.findall(r'class="[^"]*\bprimary\b', outside)) == 1 and 'id="link-new"' in outside
    assert not re.findall(r"<(?:input|textarea|select)\b(?![^>]*data-list-search)", outside) and "<pre" not in outside
    silent = [m.group(0) for m in re.finditer(r"(<span title=\"[^\"]+\">\s*)?<(?:button|summary)\b[^>]*>", body)
              if "title=" not in m.group(0)]
    assert not silent, silent
    assert 'data-link="cliente"' in outside and 'data-url="' in outside and 'id="ld-save" disabled' in body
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
    linked = page[page.index('data-fold="linked"'):]
    linked = linked[:linked.index("</section>")]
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


async def test_a_read_through_a_link_is_asked_once_more(mine, monkeypatch):
    """A connection kept open to the other instance may be closed there
    between two requests: a GET is sent again once, a POST is not."""
    real, dropped = httpx.AsyncClient.send, []

    async def send(self, request, **kwargs):
        # the request to the other instance, not the test's own to this one
        if "/links/" not in request.url.path and request.url.path in ("/api/servers", "/servers/srv/test/pull") \
                and len([m for m in dropped if m == request.method]) < 1:
            dropped.append(request.method)
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)
        return await real(self, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    assert (await mine.get("/links/cliente/api/servers", headers=as_user("admin"))).status_code == 200
    assert dropped == ["GET"]
    resp = await mine.post("/links/cliente/servers/srv/test/pull", headers=as_user("dev", post=True))
    assert resp.status_code == 502 and dropped == ["GET", "POST"]


async def test_the_menu_stays_the_viewers_inside_a_linked_machine(mine):
    """Confronto 21/11/2026 §5.2: through a link the top menu is this OmniaCLI's
    (Servers, Instances, Backups, Settings, without the link's prefix) and the
    machine is in the crumbs: Servers › cliente › the instance."""
    page = (await mine.get("/links/cliente/servers/srv", headers=as_user("admin"))).text
    start = page.index('<nav class="topnav"')
    nav = page[start:page.index("</nav>", start)]
    # the places (the language of the phone's menu comes back to this page, the link's: UX-017 §5.11)
    nav = nav.split('class="topnav-more"')[0]
    for place in ("/machines", "/instances", "/backups", "/settings"):
        assert f'href="{place}"' in nav
    assert "/links/cliente" not in nav
    start = page.index('<nav class="crumbs"')
    crumbs = page[start:page.index("</nav>", start)]
    assert crumbs.index('href="/machines"') < crumbs.index('href="/links/cliente/">cliente</a>') < crumbs.index("srv")
    # the home of the linked machine: the crumbs of the machine alone
    home = (await mine.get("/links/cliente/", headers=as_user("admin"))).text
    assert '<span aria-current="page">cliente</span>' in home
    # who looks: the account and the logout of this OmniaCLI
    assert 'href="/account"' in page and 'action="/logout"' in page


async def test_an_older_central_gets_the_old_menu(mine):
    """A central OmniaCLI that sends no menu (older): the pages draw their own
    menu, with the prefix, as before."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mine.customer), base_url="http://customer.test") as c:
        page = (await c.get("/servers/srv", headers={"Authorization": f"Bearer {LINK_TOKEN}", "Accept": "text/html",
                                                     "X-OmniaCLI-Prefix": "/links/cliente"})).text
    assert 'href="/links/cliente/#instances"' in page and 'href="/links/cliente/settings"' in page
    assert 'class="nav-link" href="/backups"' not in page


async def test_a_link_is_used_by_the_admins_and_its_users_only(mine):
    """"down" lists viewer only: admins and viewer. dev is on "cliente" only: it sees
    and opens that one, not "down", by every way a user uses a link."""
    settings = mine.app.state.settings
    assert settings.link_targets["down"].users == ("viewer",) and "dev" in settings.link_targets["cliente"].users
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
    # merge (07/12/2026): this fork's Links page keeps a link's users on its row, its dialog edits them
    assert 'data-link="down"' in page and 'data-users="viewer"' in page and "admins, and viewer" in page
    resp = await mine.post("/api/links/save", json={"name": "down", "url": "https://down.test", "token": "",
                                                     "users": ["a b"]}, headers=as_user("admin", post=True))
    assert resp.status_code == 400 and "a list of user names" in resp.json()["error"]


async def test_an_error_a_browser_opens_is_a_page(mine):
    """A page, a link, a form's button: the error is a page with the way back;
    the API keeps its JSON."""
    resp = await mine.get("/links/down/", headers=as_user("dev"))
    assert resp.status_code == 403 and resp.headers["content-type"].startswith("text/html")
    # merge (07/12/2026): a refusal a browser opens is this fork's page of a refused page (error.html), its why
    assert "<h1>No access to this page</h1>" in resp.text and "is not yours to use" in resp.text
    resp = await mine.get("/servers/nothere", headers=as_user("admin"))
    assert resp.status_code == 404 and "<h1>Page not found</h1>" in resp.text
    # merge (07/12/2026): this fork draws a 403/404 a browser opens as a page, /api/ too (to_login); a script's
    # fetch, which accepts */*, keeps its JSON
    resp = await mine.get("/api/servers/nothere/checks", headers={**as_user("admin"), "Accept": "*/*"})
    assert resp.headers["content-type"].startswith("application/json")
    resp = await mine.get("/links/down/", headers={"Authorization": as_user("dev")["Authorization"]})
    assert resp.status_code == 403 and resp.json()["detail"].startswith("The link down is not yours")
    # a form's button with no fields: a page too
    resp = await mine.post("/servers/srv/test/pull", headers=as_user("viewer", post=True))
    assert resp.headers["content-type"].startswith("text/html") and resp.status_code >= 400
