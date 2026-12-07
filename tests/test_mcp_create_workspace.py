# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""create_workspace and create_workspace_token (MCP) and POST /api/v1/workspaces, POST
/api/v1/workspaces/{workspace}/tokens (Carlo, 04/12/2026: an agent drives OmniaCLI with one token per workspace): the
panel's own Save of a workspace and of a workspace's token, with its checks and refusals, by an admin token of the
machine only. The token made is always the workspace's, never the machine's; its value comes back once, never in the
idempotency keys' file, nor in the access log, nor in a dry run."""

import json

import pytest

pytest.importorskip("mcp")  # the SDK needs Python 3.10

from omniacli import workspaceops  # noqa: E402
from omniacli.config import load_workspaces  # noqa: E402

from .test_api_v1 import V1, error_of, token  # noqa: E402
from .test_app import client  # noqa: E402,F401
from .test_mcp import HEADERS, call, rpc  # noqa: E402
from .test_workspaces import post_as, space_of, workspaces  # noqa: E402,F401

WORKSPACES = f"{V1}/workspaces"
NEW_TOOLS = {"create_workspace", "create_workspace_token"}


@pytest.fixture
def room(workspaces, env, monkeypatch):
    """A storage «main» with 500 GB free, acme and beta on it."""
    settings = env["settings"]
    settings.storage_roots = {"main": "/s"}

    async def space():
        return space_of(500, {"acme": (100, 20), "beta": (100, 20)}, root="main")
    monkeypatch.setattr(workspaceops, "space", space)
    return settings


async def tool_names(client, headers):
    return {t["name"] for t in (await rpc(client, "tools/list", headers=headers)).json()["result"]["tools"]}


async def mcp_headers(client, name, role, **more):
    return {**HEADERS, **await token(client, name, role, **more)}


def bearer(secret: str) -> dict:
    return {"Authorization": f"Bearer {secret}"}


async def scoped_token(client, settings, workspace="acme", name="acme-page-bot", role="admin") -> dict:
    """A workspace's token made on the workspace's page by its admin (mario is acme's)."""
    made = (await client.post(f"/api/workspaces/{workspace}/tokens/save", headers=post_as("mario"),
                              json={"name": name, "role": role, "new": True})).json()
    assert made.get("token"), made
    return bearer(made["token"])


async def test_create_workspace_dry_run_then_for_real(room, client, env):
    settings = room
    admin = await mcp_headers(client, "boss", "admin")
    before = settings.workspaces_file.read_text() if settings.workspaces_file.exists() else ""
    plan = await call(client, "create_workspace", headers=admin, name="sarp", label="SARP", disk_gb=50, memory_gb=4,
                      cpus=2, members={"zoe": "developer"})
    # dry_run is the default: nothing made, what would be said
    assert plan["dry_run"] is True and plan["workspace"]["name"] == "sarp", plan
    assert plan["workspace"]["limits"] == {"disk_gb": 50, "memory_gb": 4, "cpus": 2}
    assert plan["workspace"]["storage"] == "main" and plan["workspace"]["members"] == {"zoe": "developer"}
    assert "sarp" not in settings.workspaces
    assert (settings.workspaces_file.read_text() if settings.workspaces_file.exists() else "") == before
    made = await call(client, "create_workspace", headers=admin, name="sarp", label="SARP", disk_gb=50, memory_gb=4,
                      cpus=2, members={"zoe": "developer"}, dry_run=False)
    assert made["ok"] is True and made["dry_run"] is False and made["workspace"]["name"] == "sarp", made
    stored = load_workspaces(settings.workspaces_file)["sarp"]
    assert stored.limits == {"disk_gb": 50, "memory_gb": 4, "cpus": 2} and stored.storage == "main"
    assert stored.label == "SARP" and stored.members == {"zoe": "developer"}
    # the panel's refusals, unchanged
    for args, said in (({"name": "sarp"}, "already exists"), ({"name": "Bad_Name"}, "lower case"),
                       ({"name": "x1", "members": {"ghost": "user"}}, "No user ghost"),
                       ({"name": "x2", "domain": "acme.example.com"}, "in two workspaces"),
                       ({"name": "x3", "storage": "nope"}, "not one of workspaces.storage"),
                       ({"name": "x4", "disk_gb": 900}, "do not fit")):
        for dry_run in (True, False):
            result = await call(client, "create_workspace", headers=admin,
                                **{"disk_gb": 10, "dry_run": dry_run, **args})
            assert said in result.get("error", ""), (args, dry_run, result)
    assert set(settings.workspaces) == {"acme", "beta", "sarp"}
    # every call in the access log, with what was made (NIS 2)
    entries = client.app.state.access_log.recent()
    assert any("workspace sarp created" in e.get("detail", "") and e.get("name") == "boss" for e in entries), entries


async def test_create_workspace_over_rest(room, client, env):
    settings = room
    admin = await token(client, "boss", "admin")
    resp = await client.post(WORKSPACES, headers=admin, json={"name": "sarp", "disk_gb": 50, "memory_gb": 4})
    assert resp.status_code == 200, resp.text
    assert resp.json()["dry_run"] is True and "sarp" not in settings.workspaces
    resp = await client.post(WORKSPACES, headers=admin, json={"name": "sarp", "disk_gb": 50, "memory_gb": 4,
                                                              "dry_run": False})
    assert resp.status_code == 200 and resp.json()["ok"] is True, resp.text
    assert settings.workspaces["sarp"].limits == {"disk_gb": 50, "memory_gb": 4}
    error_of(await client.post(WORKSPACES, headers=admin, json={"name": "sarp", "disk_gb": 50, "dry_run": False}),
             400, "refused")
    # the same key, the same answer; another body with it, a conflict
    key = {**admin, "Idempotency-Key": "ws-gamma-1"}
    first = await client.post(WORKSPACES, headers=key, json={"name": "gamma", "disk_gb": 20, "dry_run": False})
    again = await client.post(WORKSPACES, headers=key, json={"name": "gamma", "disk_gb": 20, "dry_run": False})
    assert first.status_code == again.status_code == 200 and again.headers.get("Idempotent-Replayed") == "true"
    assert again.json() == first.json()
    error_of(await client.post(WORKSPACES, headers=key, json={"name": "delta", "disk_gb": 20, "dry_run": False}),
             409, "idempotency_conflict")


async def test_create_workspace_is_the_machine_admins_only(room, client, env):
    settings = room
    developer = await mcp_headers(client, "dev-bot", "developer")
    ci = await mcp_headers(client, "ci-bot", "admin", ci=True)
    limited = await mcp_headers(client, "lim", "admin", servers=["srv"])
    scoped = {**HEADERS, **await scoped_token(client, settings)}
    admin = await mcp_headers(client, "boss", "admin")
    assert NEW_TOOLS <= await tool_names(client, admin)
    for headers in (developer, ci, limited, scoped):
        assert not NEW_TOOLS & await tool_names(client, headers), headers
        for tool, args in (("create_workspace", {"name": "sarp", "disk_gb": 10, "dry_run": False}),
                           ("create_workspace_token", {"workspace": "beta", "name": "x-bot", "dry_run": False})):
            refused = await call(client, tool, headers=headers, **args)
            assert "error" in refused, (tool, headers, refused)
    for headers, said in ((developer, "role admin"), (ci, "CI token"), (limited, "some servers"),
                          (scoped, "")):
        rest = {"Authorization": headers["Authorization"]}
        for path, body in ((WORKSPACES, {"name": "sarp", "disk_gb": 10, "dry_run": False}),
                           (f"{WORKSPACES}/beta/tokens", {"name": "x-bot", "dry_run": False}),
                           # a dry run too: it tells nothing of the machine to who may not
                           (WORKSPACES, {"name": "sarp", "disk_gb": 10})):
            resp = await client.post(path, headers=rest, json=body)
            assert resp.status_code == 403 and said in resp.json()["error"]["message"], (headers, resp.text)
    assert "sarp" not in settings.workspaces and "x-bot" not in settings.tokens


async def test_create_workspace_token_dry_run_then_once(room, client, env):
    settings = room
    admin = await mcp_headers(client, "boss", "admin")
    plan = await call(client, "create_workspace_token", headers=admin, workspace="acme", name="charles-acme",
                      role="developer")
    assert plan["dry_run"] is True and plan["token"] is None and plan["workspace"] == "acme", plan
    assert "charles-acme" not in settings.tokens
    made = await call(client, "create_workspace_token", headers=admin, workspace="acme", name="charles-acme",
                      role="developer", dry_run=False)
    secret = made["token"]
    assert isinstance(secret, str) and len(secret) >= 32, made
    assert made["workspace"] == "acme" and made["role"] == "developer" and made["ci"] is False
    assert settings.token_workspace("charles-acme") == "acme" and settings.token_role("charles-acme") == "developer"
    # its value is the answer's only: not in the access log, not in the idempotency keys' file
    assert secret not in json.dumps(client.app.state.access_log.recent())
    # the same name again: the panel's refusal
    again = await call(client, "create_workspace_token", headers=admin, workspace="acme", name="charles-acme",
                       dry_run=False)
    assert "already" in again["error"], again
    assert "error" in await call(client, "create_workspace_token", headers=admin, workspace="nope", name="n-bot",
                                 dry_run=False)
    # the panel's rules on what it offers: servers of the workspace only, a person of the workspace only
    for args, said in (({"servers": ["other"]}, "No server other"), ({"person": "zoe"}, "not a user of acme"),
                       ({"role": "root"}, "role")):
        result = await call(client, "create_workspace_token", headers=admin, workspace="acme", name="t-bot",
                            dry_run=False, **args)
        assert said in result.get("error", ""), (args, result)


async def test_the_token_made_is_the_workspaces_only(room, client, env):
    """Even with the role admin: it sees its workspace, never another's server, never a machine's tool."""
    settings = room
    admin = await mcp_headers(client, "boss", "admin")
    made = await call(client, "create_workspace_token", headers=admin, workspace="acme", name="charles-acme",
                      role="admin", dry_run=False)
    beta = await call(client, "create_workspace_token", headers=admin, workspace="beta", name="charles-beta",
                      role="admin", dry_run=False)
    mine = {**HEADERS, **bearer(made["token"])}
    other = {**HEADERS, **bearer(beta["token"])}
    assert settings.token_workspace("charles-acme") == "acme"
    assert [s["name"] for s in await call(client, "list_servers", headers=mine)] == ["srv"]
    assert "production" in await call(client, "server_status", headers=mine, server_name="srv")
    # another workspace's server: as if it did not exist
    assert await call(client, "list_servers", headers=other) == []
    assert "No active server srv" in (await call(client, "server_status", headers=other, server_name="srv"))["error"]
    # never a machine's tool: neither listed nor answered
    tools = await tool_names(client, mine)
    assert not (NEW_TOOLS | {"read_server", "add_draft_server", "list_links"}) & tools
    for tool, args in (("create_workspace", {"name": "evil", "disk_gb": 1, "dry_run": False}),
                       ("create_workspace_token", {"workspace": "acme", "name": "evil-bot", "dry_run": False}),
                       ("read_server", {"server_name": "srv"})):
        assert "error" in await call(client, tool, headers=mine, **args), tool
    # the same over REST
    assert [r["server"] for r in (await client.get(f"{V1}/instances", headers=bearer(made["token"]))).json()] \
        == ["srv", "srv"]
    assert (await client.get(f"{V1}/instances", headers=bearer(beta["token"]))).json() == []
    error_of(await client.get(f"{V1}/instances/srv/production", headers=bearer(beta["token"])), 403, "forbidden")
    for path, body in ((WORKSPACES, {"name": "evil", "disk_gb": 1, "dry_run": False}),
                       (f"{WORKSPACES}/acme/tokens", {"name": "evil-bot", "dry_run": False})):
        assert (await client.post(path, headers=bearer(made["token"]), json=body)).status_code == 403
    assert "evil" not in settings.workspaces and "evil-bot" not in settings.tokens


async def test_a_ci_token_made_never_touches_production(room, client, env):
    admin = await mcp_headers(client, "boss", "admin")
    made = await call(client, "create_workspace_token", headers=admin, workspace="acme", name="ci-acme",
                      role="admin", ci=True, dry_run=False)
    assert made["ci"] is True and room.token_ci("ci-acme")
    ci = {**HEADERS, **bearer(made["token"])}
    refused = await call(client, "restart_instance", headers=ci, server_name="srv", role="production",
                         confirm="srv")
    assert "CI token" in refused["error"], refused
    error_of(await client.post(f"{V1}/instances/srv/production/restart", headers=bearer(made["token"]),
                               json={"confirm": "srv"}), 403, "production_by_hand")


async def test_a_replay_never_shows_the_value_again(room, client, env):
    admin = await mcp_headers(client, "boss", "admin")
    args = {"workspace": "acme", "name": "charles-acme", "role": "developer", "dry_run": False,
            "idempotency_key": "tok-1"}
    first = await call(client, "create_workspace_token", headers=admin, **args)
    again = await call(client, "create_workspace_token", headers=admin, **args)
    assert first["token"] and again["token"] is None and again["exists"] is True, again
    assert again["name"] == "charles-acme" and again["workspace"] == "acme"
    keys = client.app.state.api_guard.idempotency.path.read_text()
    assert first["token"] not in keys and "charles-acme" in keys
    # REST: the same
    rest = {**await token(client, "boss2", "admin"), "Idempotency-Key": "tok-2"}
    body = {"name": "charles-acme2", "role": "developer", "dry_run": False}
    first = await client.post(f"{WORKSPACES}/acme/tokens", headers=rest, json=body)
    again = await client.post(f"{WORKSPACES}/acme/tokens", headers=rest, json=body)
    assert first.status_code == again.status_code == 200, (first.text, again.text)
    assert first.json()["token"] and again.json()["token"] is None and again.json()["exists"] is True
    assert again.headers.get("Idempotent-Replayed") == "true"
    assert first.json()["token"] not in client.app.state.api_guard.idempotency.path.read_text()


async def test_the_audit_names_who_made_which_token_never_its_value(room, client, env):
    admin = await mcp_headers(client, "boss", "admin")
    made = await call(client, "create_workspace_token", headers=admin, workspace="acme", name="charles-acme",
                      role="developer", ci=True, dry_run=False)
    rest = await token(client, "boss2", "admin")
    other = (await client.post(f"{WORKSPACES}/beta/tokens", headers=rest,
                               json={"name": "charles-beta", "dry_run": False})).json()
    entries = client.app.state.access_log.recent()
    said = [e for e in entries if "token charles-acme of acme made" in e.get("detail", "")]
    assert said and said[-1]["name"] == "boss" and "ci" in said[-1]["detail"], entries
    said = [e for e in entries if "token charles-beta of beta made" in e.get("detail", "")]
    assert said and said[-1]["name"] == "boss2", entries
    text = json.dumps(entries)
    assert made["token"] not in text and other["token"] not in text
    log = client.app.state.access_log
    for base in (log.path, log.failed_path):
        if base.exists():
            assert made["token"] not in base.read_text() and other["token"] not in base.read_text()


async def test_a_token_of_neutralized_copies_only_makes_none_without_the_mark(room, client, env):
    """It would get past its own mark: the token it makes must carry it too."""
    neutral = await mcp_headers(client, "neutral-bot", "admin", neutralized_only=True)
    refused = await call(client, "create_workspace_token", headers=neutral, workspace="acme", name="n-bot",
                         dry_run=False)
    assert "neutralized_only" in refused["error"], refused
    made = await call(client, "create_workspace_token", headers=neutral, workspace="acme", name="n-bot",
                      neutralized_only=True, dry_run=False)
    assert made["token"] and made["neutralized_only"] is True, made


@pytest.mark.parametrize("english, italian", [
    ("A workspace and its tokens are made with a token of the machine: a workspace's token never reaches them",
     "Un workspace e i suoi token si creano con un token della macchina: il token di un workspace non ci arriva mai"),
    ("A CI token never makes a workspace or a token", "Un token di CI non crea mai un workspace né un token"),
    ("This token reaches some servers only: a workspace and its tokens are made with a token of the whole machine",
     "Questo token raggiunge solo alcuni server: un workspace e i suoi token si creano con un token di tutta la "
     "macchina"),
    ("A workspace and its tokens need a token of the machine with the role admin; this one is developer",
     "Un workspace e i suoi token richiedono un token della macchina con il ruolo admin; questo è developer"),
    ("The token neutral-bot makes neutralized copies only: the token it makes is marked neutralized_only too",
     "Il token neutral-bot crea solo copie neutralizzate: anche il token che crea va marcato neutralized_only"),
    ("This token was made by the first call with this key: its value is shown once only",
     "Questo token è stato creato dalla prima chiamata con questa chiave: il suo valore si mostra una volta sola"),
])
def test_the_new_texts_in_italian(english, italian):
    from omniacli import i18n

    i18n.catalog.cache_clear()
    i18n._patterns.cache_clear()
    i18n._tr.cache_clear()
    assert i18n.tr("it", english) == italian


def test_the_readme_and_the_instructions_name_them():
    from pathlib import Path

    from omniacli import apiv1, mcp_server

    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for row in ("| `create_workspace` |", "| `create_workspace_token` |", "| `POST /api/v1/workspaces` |",
                "| `POST /api/v1/workspaces/{workspace}/tokens` |"):
        assert row in readme, row
    assert NEW_TOOLS <= set(mcp_server.MACHINE_TOOLS) & set(mcp_server.NOT_FOR_CI) & set(mcp_server.NOT_FOR_LIMITED)
    assert apiv1.V1_TOOLS[("POST", "/api/v1/workspaces")] == ("create_workspace",)
    assert all(t in mcp_server._instructions() for t in NEW_TOOLS)


async def test_a_link_or_an_oauth_token_never_makes_one(room, client, env):
    """(review, 04/12/2026) Through a link (call_linked from another machine: the link is admin here) or with an
    OAuth token of an admin person: refused, as a workspace's token; only a token of this machine's token page."""
    from .test_app import access
    from .test_oauth import bearer as oauth_bearer
    from .test_oauth import connect

    settings = room
    link = (await access(client, "links/save", {"name": "central", "role": "admin", "new": True})).json()
    _, oauth = await connect(client, level="production")
    for headers in ({**HEADERS, "Authorization": f"Bearer {link['token']}"},
                    {**HEADERS, **oauth_bearer(oauth["access_token"])}):
        assert not NEW_TOOLS & await tool_names(client, headers)
        for tool, args in (("create_workspace", {"name": "sarp", "disk_gb": 10, "dry_run": False}),
                           ("create_workspace", {"name": "sarp", "disk_gb": 10}),
                           ("create_workspace_token", {"workspace": "acme", "name": "x-bot", "role": "admin",
                                                       "dry_run": False})):
            refused = await call(client, tool, headers=headers, **args)
            assert "error" in refused and "token of the machine" in refused["error"], (tool, refused)
    assert "sarp" not in settings.workspaces and "x-bot" not in settings.tokens


@pytest.mark.parametrize("limit", ["memory_gb", "cpus", "disk_gb"])
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
async def test_a_limit_that_is_not_a_number_is_refused(room, client, env, limit, value):
    """(review) NaN and infinity are no limit: refused before anything is written, never a 500."""
    settings = room
    admin = {**await token(client, "boss", "admin"), "Content-Type": "application/json"}
    for dry_run in ("true", "false"):
        content = '{"name": "w", ' + ('' if limit == "disk_gb" else '"disk_gb": 5, ') + \
                  f'"{limit}": {value}, "dry_run": {dry_run}}}'
        resp = await client.post(WORKSPACES, headers=admin, content=content)
        assert resp.status_code in (400, 422), (resp.status_code, resp.text)
    assert "w" not in settings.workspaces
    mcp = await mcp_headers(client, "boss2", "admin")
    refused = await call(client, "create_workspace", headers=mcp, **{"name": "w", "disk_gb": 5, limit: float(value),
                                                                     "dry_run": False})
    assert "error" in refused and "w" not in settings.workspaces, refused


async def test_a_dry_run_replayed_says_nothing_was_made(room, client, env):
    """(review) A dry run with an Idempotency-Key, asked again: still a dry run, never «made by the first call»."""
    rest = {**await token(client, "boss", "admin"), "Idempotency-Key": "dry-1"}
    body = {"name": "charles-acme", "role": "developer"}
    first = await client.post(f"{WORKSPACES}/acme/tokens", headers=rest, json=body)
    again = await client.post(f"{WORKSPACES}/acme/tokens", headers=rest, json=body)
    assert first.json()["dry_run"] is True and again.json()["dry_run"] is True
    assert again.json()["exists"] is False and not again.json().get("note"), again.json()
    assert "charles-acme" not in room.tokens


async def test_a_token_whose_person_cannot_be_written_is_not_made(room, client, env, monkeypatch):
    """07/12/2026: the token was stored, then the workspaces file (the person it acts for) could not be written: an
    orphan token stayed, with no person to cap it. All or nothing: refused, no token, the users file as it was; over
    MCP, REST and the page."""
    from omniacli import app as app_module
    settings = room
    mcp = await mcp_headers(client, "boss", "admin")
    rest = await token(client, "boss-rest", "admin")
    users_before = settings.users_file.read_bytes()

    def broken(*args, **kwargs):
        raise OSError("No space left on device")
    monkeypatch.setattr(app_module, "save_workspaces", broken)
    refused = await call(client, "create_workspace_token", headers=mcp, workspace="acme", name="t-mcp",
                         role="developer", person="mario", dry_run=False)
    assert "No space left" in refused.get("error", ""), refused
    resp = await client.post(f"{WORKSPACES}/acme/tokens", headers=rest,
                             json={"name": "t-rest", "role": "developer", "person": "mario", "dry_run": False})
    assert resp.status_code >= 400 and "No space left" in resp.text, resp.text
    page = await client.post("/api/workspaces/acme/tokens/save", headers=post_as("mario"),
                             json={"name": "t-page", "role": "developer", "person": "mario", "new": True})
    assert page.status_code >= 400 and "No space left" in page.text, page.text
    for name in ("t-mcp", "t-rest", "t-page"):
        assert name not in settings.tokens and settings.token_workspace(name) == "", name
    assert settings.users_file.read_bytes() == users_before
    assert not any(" made: " in e.get("detail", "") and "t-" in e.get("detail", "")
                   for e in client.app.state.access_log.recent())
    # (review) another error than an OSError: written back too, the error not hidden
    monkeypatch.setattr(app_module, "save_workspaces", lambda *a, **k: 1 / 0)
    failed = await call(client, "create_workspace_token", headers=mcp, workspace="acme", name="t-bug",
                        role="developer", person="mario", dry_run=False)
    assert "error" in failed, failed
    assert "t-bug" not in settings.tokens and settings.users_file.read_bytes() == users_before
    # (review) the users file cannot be written back either: the token stays, and the access log says so
    monkeypatch.setattr(app_module, "save_workspaces", broken)
    real, writes = app_module.save_access, []

    def once(*args, **kwargs):
        writes.append(1)
        if len(writes) > 1:
            raise OSError("No space left on device")
        return real(*args, **kwargs)
    monkeypatch.setattr(app_module, "save_access", once)
    refused = await call(client, "create_workspace_token", headers=mcp, workspace="acme", name="t-left",
                         role="developer", person="mario", dry_run=False)
    assert "No space left" in refused.get("error", "") and "t-left" in settings.tokens
    assert any("token t-left of acme made, the person it acts for not written" in e.get("detail", "")
               for e in client.app.state.access_log.recent())
