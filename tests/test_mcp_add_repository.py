# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""add_repository (MCP) and POST /api/v1/instances/{server}/repositories: a repository added to an instance of a
workspace by a token, as «Add a repository» does it (Carlo, 01/12/2026): cloned into production and test, each on its
branch (another for test, as the dialog offers), named in both odoo.conf, both restarted, with the git credentials of
the host. The dialog's role (admin) and capability (modules); it touches production, so a production asks
confirm = the server's name, as every production tool; never a CI token; no secret in the job or in an error."""

import pytest

pytest.importorskip("mcp")  # the SDK needs Python 3.10

from omniacli import gitcredentials, ops, stagings, workspaceops  # noqa: E402

from .conftest import commit, sh  # noqa: E402
from .httpsgit import GitServer, available  # noqa: E402
from .test_api_v1 import V1, done, error_of, token  # noqa: E402
from .test_app import client, wait_job  # noqa: E402,F401
from .test_mcp import HEADERS, call, rpc, token_headers  # noqa: E402
from .test_workspace_repositories import URL, instance  # noqa: E402,F401
from .test_workspaces import post_as, workspaces  # noqa: E402,F401

# the real clone, before the instance fixture records it
REAL_CLONE = workspaceops.clone
SECRET = "s3cr3t-T0KEN-of-the-host"
ROUTE = f"{V1}/instances/acme-main/repositories"


def good(**more) -> dict:
    return {"server_name": "acme-main", "url": URL, "branch": "17.0", "test_branch": "17.0-dev", "name": "custom",
            **more}


async def tool_names(client, headers):
    return {t["name"] for t in (await rpc(client, "tools/list", headers=headers)).json()["result"]["tools"]}


def untouched(instance) -> bool:
    calls, server = instance["calls"], instance["settings"].servers["acme-main"]
    return (calls["clone"] == calls["conf"] == calls["restart"] == []
            and server.production.repositories == [] and server.test.repositories == [])


def a_staging(env):
    stagings.save(env["settings"].servers_file.parent / stagings.FILE,
                  {"acme-main": {"parent": "other", "created": "x"}})


async def test_add_repository_by_mcp(instance, client, env):
    calls, settings = instance["calls"], instance["settings"]
    admin = await token_headers(client, "boss", "admin")
    viewer = await token_headers(client, "viewer-bot", "user")
    # the dialog is an admin's: a developer's token does not list it, and is refused when it calls it anyway
    assert "add_repository" not in await tool_names(client, HEADERS)
    assert "add_repository" in await tool_names(client, admin)
    for headers in (HEADERS, viewer):
        refused = await call(client, "add_repository", headers=headers, **good(confirm="acme-main"))
        assert "needs an MCP token with role admin" in refused["error"], refused
    # it touches production: its name typed, as for every production tool
    for confirm in ("", "acme"):
        refused = await call(client, "add_repository", headers=admin, **good(confirm=confirm))
        assert "confirm" in refused["error"], refused
    assert untouched(instance)
    answer = await call(client, "add_repository", headers=admin, **good(confirm="acme-main", wait_seconds=30))
    assert answer["status"] == "success", answer
    assert answer["source"] == "mcp: token boss" and answer["instances"] == ["acme-main/production",
                                                                             "acme-main/test"]
    assert answer["title"] == "Add repository custom to acme-main"
    assert answer["result"]["repository"] == "custom" and answer["result"]["repositories"] == ["custom"]
    # as the dialog: each role on its branch, with the credentials of the host, both odoo.conf, both restarted
    assert calls["clone"] == [("main", "production", "custom", URL, "17.0", True),
                              ("main", "test", "custom", URL, "17.0-dev", True)]
    assert calls["conf"] == [("production", ["custom"]), ("test", ["custom"])]
    assert calls["restart"] == ["acme-main/production", "acme-main/test"]
    server = settings.servers["acme-main"]
    assert [(r.name, r.branch) for r in server.production.repositories] == [("custom", "17.0")]
    assert [(r.name, r.branch) for r in server.test.repositories] == [("custom", "17.0-dev")]
    # the dialog's checks, unchanged
    for args, said in (({"name": "custom"}, "already"), ({"name": "a/b"}, "not a repository name"),
                       ({"name": "x", "branch": "--x"}, "not a branch"),
                       ({"name": "x", "test_branch": "a..b"}, "not a branch"),
                       ({"name": "x", "url": "http://github.com/a/b.git"}, "not the address"),
                       ({"name": "x", "server_name": "nope"}, "No active server nope")):
        result = await call(client, "add_repository", headers=admin, **good(confirm="acme-main", **args))
        assert said in result["error"], (args, result)
    assert len(calls["clone"]) == 2
    # no test_branch: test follows the same branch, as the dialog
    answer = await call(client, "add_repository", headers=admin, server_name="acme-main", url=URL.replace(
        "odoo-custom", "other"), branch="17.0", confirm="acme-main", wait_seconds=30)
    assert answer["status"] == "success", answer
    assert [c[2:5] for c in calls["clone"][2:]] == [("other", URL.replace("odoo-custom", "other"), "17.0")] * 2
    # every call in the access log (NIS 2)
    entries = client.app.state.access_log.recent()
    assert sum(e["detail"] == "tools/call add_repository" for e in entries) >= 12


async def test_add_repository_on_a_staging_needs_no_confirm(instance, client, env):
    """A staging's production is a copy: no confirm, the dialog's role still."""
    a_staging(env)
    refused = await call(client, "add_repository", **good())
    assert "role admin" in refused["error"] and untouched(instance)
    admin = await token_headers(client, "boss", "admin")
    answer = await call(client, "add_repository", headers=admin, **good(wait_seconds=30))
    assert answer["status"] == "success", answer
    assert instance["calls"]["restart"] == ["acme-main/production", "acme-main/test"]


async def test_add_repository_never_a_ci_token(instance, client, env):
    ci = await token(client, "ci-bot", "admin", ci=True)
    refused = await call(client, "add_repository", headers={**HEADERS, **ci}, **good(confirm="acme-main"))
    assert "CI token" in refused["error"], refused
    error_of(await client.post(ROUTE, headers=ci, json={"url": URL, "branch": "17.0", "confirm": "acme-main"}),
             403, "production_by_hand")
    # a staging's too: the dialog is a person's
    a_staging(env)
    refused = await call(client, "add_repository", headers={**HEADERS, **ci}, **good())
    assert "CI token" in refused["error"], refused
    error_of(await client.post(ROUTE, headers=ci, json={"url": URL, "branch": "17.0"}), 403, "production_by_hand")
    assert untouched(instance)


async def test_add_repository_tokens_that_do_not_reach_it(instance, client, env):
    """Another workspace's token, a token limited to other servers, a workspace's developer: refused; the workspace's
    admin adds it."""
    settings = instance["settings"]
    settings.workspaces["beta"].members["eva"] = "admin"
    beta = (await client.post("/api/workspaces/beta/tokens/save", headers=post_as("eva"), json={
        "name": "beta-bot", "role": "developer", "new": True})).json()
    beta_admin = (await client.post("/api/workspaces/beta/tokens/save", headers=post_as("eva"), json={
        "name": "beta-admin", "role": "admin", "new": True})).json()
    limited = await token(client, "lim", "admin", servers=["srv"])
    for made in (beta, beta_admin):
        headers = {**HEADERS, "Authorization": f"Bearer {made['token']}"}
        result = await call(client, "add_repository", headers=headers, **good(confirm="acme-main"))
        assert "No active server acme-main" in result["error"] or "role admin" in result["error"], result
        assert (await client.post(ROUTE, headers={"Authorization": f"Bearer {made['token']}"},
                                  json={"url": URL, "branch": "17.0", "confirm": "acme-main"})).status_code in (403, 404)
    result = await call(client, "add_repository", headers={**HEADERS, **limited}, **good(confirm="acme-main"))
    assert "No active server acme-main" in result["error"], result
    error_of(await client.post(ROUTE, headers=limited, json={"url": URL, "branch": "17.0", "confirm": "acme-main"}),
             404, "not_found")
    acme_dev = (await client.post("/api/workspaces/acme/tokens/save", headers=post_as("mario"), json={
        "name": "acme-dev", "role": "developer", "new": True})).json()
    result = await call(client, "add_repository", headers={**HEADERS, "Authorization": f"Bearer {acme_dev['token']}"},
                        **good(confirm="acme-main"))
    assert "role admin" in result["error"], result
    assert untouched(instance)
    acme_admin = (await client.post("/api/workspaces/acme/tokens/save", headers=post_as("mario"), json={
        "name": "acme-admin", "role": "admin", "new": True})).json()
    answer = await call(client, "add_repository", headers={**HEADERS, "Authorization": f"Bearer {acme_admin['token']}"},
                        **good(confirm="acme-main", wait_seconds=30))
    assert answer["status"] == "success", answer


async def test_add_repository_by_rest(instance, client, env):
    calls = instance["calls"]
    viewer = await token(client, "viewer-bot", "user")
    body = {"url": URL, "branch": "17.0", "test_branch": "17.0-dev", "name": "custom"}
    error_of(await client.post(ROUTE, headers=viewer, json={**body, "confirm": "acme-main"}), 403, "read_only_token")
    developer = await token(client, "dev-bot", "developer")
    error_of(await client.post(ROUTE, headers=developer, json={**body, "confirm": "acme-main"}),
             403, "production_level_required")
    admin = await token(client, "boss", "admin")
    error_of(await client.post(ROUTE, headers=admin, json=body), 400, "confirm_required")
    error_of(await client.post(ROUTE, headers=admin, json={**body, "confirm": "acme-main", "branch": "--x"}),
             400, "refused")
    error_of(await client.post(f"{V1}/instances/nope/repositories", headers=admin, json={**body, "confirm": "nope"}),
             404, "not_found")
    assert untouched(instance)
    resp = await client.post(ROUTE, headers=admin, json={**body, "confirm": "acme-main"})
    assert resp.status_code == 202, resp.text
    job = await done(client, admin, resp.json()["job"]["id"])
    assert job["status"] == "success" and job["source"] == "api: token boss", job
    assert calls["clone"] == [("main", "production", "custom", URL, "17.0", True),
                              ("main", "test", "custom", URL, "17.0-dev", True)]
    assert any(e["detail"].startswith(f"POST {ROUTE}") and e.get("status") == 202
               for e in client.app.state.access_log.recent())
    # a staging: a developer still not (the dialog's role), an admin without confirm
    a_staging(env)
    error_of(await client.post(ROUTE, headers=developer, json={**body, "name": "two"}), 403, "forbidden")
    resp = await client.post(ROUTE, headers=admin, json={**body, "name": "two"})
    assert resp.status_code == 202, resp.text


async def test_the_dialog_calls_the_same_code(instance, client):
    """«Add a repository» starts the job the tool starts: one function (as checkout_branch for the Update dialog)."""
    resp = await client.post("/api/workspaces/acme/repositories/add", headers=post_as("mario"), json={
        "server": "acme-main", "url": URL, "production_branch": "17.0", "test_branch": "17.0-dev", "name": "custom"})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success" and job["source"] == "manual: mario", job
    assert job["title"] == "Add repository custom to acme-main"


async def test_no_secret_in_the_job_or_the_errors(instance, client, env, monkeypatch):
    """The token of the host is in the credentials, never in the job's lines, its error, its result, nor in a
    refusal: an address with a user or a token in it is refused without saying it back."""
    settings = instance["settings"]
    gitcredentials.save(settings.credentials_file, {"workspace:acme": {"127.0.0.1:1": gitcredentials.check(
        "127.0.0.1:1", "bot", SECRET)}})
    admin = await token_headers(client, "boss", "admin")
    refused = await call(client, "add_repository", headers=admin, **good(
        confirm="acme-main", url=f"https://bot:{SECRET}@127.0.0.1:1/acme/custom.git"))
    assert "no user or token" in refused["error"] and SECRET not in refused["error"], refused
    rest = await client.post(ROUTE, headers=await token(client, "boss2", "admin"), json={
        "url": f"https://bot:{SECRET}@127.0.0.1:1/acme/custom.git", "branch": "17.0", "confirm": "acme-main"})
    assert rest.status_code == 400 and SECRET not in rest.text
    # a real clone that cannot reach the host: the job fails, its lines carry no token
    monkeypatch.setattr(workspaceops, "clone", REAL_CLONE)
    answer = await call(client, "add_repository", headers=admin, **good(
        confirm="acme-main", url="https://127.0.0.1:1/acme/custom.git", wait_seconds=60))
    assert answer["status"] == "failed", answer
    log = await call(client, "job_log", headers=admin, job_id=answer["id"])
    assert SECRET not in str(answer) and SECRET not in str(log)
    assert settings.servers["acme-main"].production.repositories == []


@pytest.mark.skipif(not available(), reason="git http-backend is not installed")
async def test_a_clone_over_https_from_a_local_ca(instance, client, env, tmp_path, monkeypatch):
    """The real code path: a git server over https on 127.0.0.1 with a certificate of a throwaway CA (trusted through
    GIT_SSL_CAINFO in this test's commands only, never installed), a user and a token the server asks; the token of
    the host in the workspace's git credentials, as on a VPS whose repositories are local to the host."""
    settings = instance["settings"]
    root = tmp_path / "git-root"
    (root / "acme").mkdir(parents=True)
    remote = root / "acme" / "custom.git"
    sh("git", "init", "-q", "--bare", "-b", "17.0", str(remote))
    seed = tmp_path / "seed"
    sh("git", "clone", "-q", str(remote), str(seed))
    prod_sha = commit(seed, "__init__.py", "", "production's")
    sh("git", "push", "-q", "origin", "HEAD:17.0", cwd=seed)
    test_sha = commit(seed, "feature.py", "", "test's")
    sh("git", "push", "-q", "origin", "HEAD:17.0-dev", cwd=seed)
    monkeypatch.setattr(workspaceops, "clone", REAL_CLONE)
    with GitServer(root, tmp_path / "certs", "bot", SECRET) as git:
        monkeypatch.setitem(ops._ENV, "GIT_SSL_CAINFO", str(git.ca))
        gitcredentials.save(settings.credentials_file, {"workspace:acme": {git.host: gitcredentials.check(
            git.host, "bot", SECRET)}})
        admin = await token_headers(client, "boss", "admin")
        answer = await call(client, "add_repository", headers=admin, server_name="acme-main",
                            url=git.url("acme/custom.git"), branch="17.0", test_branch="17.0-dev",
                            confirm="acme-main", wait_seconds=60)
        log = await call(client, "job_log", headers=admin, job_id=answer["id"])
        asked = list(git.asked)
        # without the CA the same clone is refused: the certificate is really checked
        monkeypatch.delitem(ops._ENV, "GIT_SSL_CAINFO")
        refused = await call(client, "add_repository", headers=admin, server_name="acme-main",
                             url=git.url("acme/custom.git"), branch="17.0", name="again", confirm="acme-main",
                             wait_seconds=60)
    assert answer["status"] == "success", (answer, log)
    # the server asked the credentials, and git gave them
    assert any(not ok for _, ok in asked) and any(ok for _, ok in asked), asked
    server = settings.servers["acme-main"]
    prod, test = server.production.repository("custom"), server.test.repository("custom")
    assert (prod.branch, sh("git", "rev-parse", "HEAD", cwd=prod.path)) == ("17.0", prod_sha)
    assert (test.branch, sh("git", "rev-parse", "HEAD", cwd=test.path)) == ("17.0-dev", test_sha)
    # the address kept as given, without the token; the token nowhere in the job
    assert sh("git", "remote", "get-url", "origin", cwd=prod.path) == git.url("acme/custom.git")
    assert SECRET not in (prod.path / ".git" / "config").read_text()
    assert SECRET not in str(answer) and SECRET not in str(log)
    assert refused["status"] == "failed" and server.production.repository("again") is None, refused


def test_registered_everywhere():
    from omniacli import apiv1, capabilities, mcp_server

    assert mcp_server.TOOL_ROLES["add_repository"] == "admin"
    assert "add_repository" in mcp_server.WRITE_TOOLS
    assert capabilities.TOOLS["add_repository"] == "modules"
    assert capabilities.ROUTES[("POST", "/api/v1/instances/{server}/repositories")] == "modules"
    assert apiv1.V1_WORKSPACE_TOOLS[("POST", "/api/v1/instances/{server}/repositories")] == ("add_repository",)
    assert "add_repository" in mcp_server._instructions()


def test_readme_lists_it():
    from pathlib import Path

    readme = (Path(__file__).parent.parent / "README.md").read_text()
    assert "| `add_repository` |" in readme
    assert "| `POST /api/v1/instances/{server}/repositories` |" in readme


def test_check_repository_is_unchanged():
    assert workspaceops.REPOSITORY_URL.fullmatch("https://127.0.0.1:8443/acme/custom.git")
    workspaceops.check_repository("custom", "https://127.0.0.1:8443/acme/custom.git", "17.0")

