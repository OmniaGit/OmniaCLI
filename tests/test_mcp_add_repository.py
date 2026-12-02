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


# --- the review of 5a043e9..936c550 ----------------------------------------------------------------------------

# every form of an address with a credential in it: an ssh user with a token, a token with a / in it, another scheme
WITH_SECRET = (f"ssh://git:{SECRET}@github.com/acme/custom.git", f"https://bot:{SECRET}/x{SECRET}@github.com/a/b.git",
               f"ftp://u:{SECRET}@github.com/acme/custom.git", f"https://bot:{SECRET}@github.com/acme/custom.git",
               f"bot:{SECRET}@github.com:acme/custom.git")


async def test_no_secret_in_a_refusal_whatever_the_form(instance, client):
    admin_mcp = await token_headers(client, "boss", "admin")
    admin = await token(client, "boss2", "admin")
    for url in WITH_SECRET:
        refused = await call(client, "add_repository", headers=admin_mcp, **good(confirm="acme-main", url=url))
        assert "error" in refused and SECRET not in refused["error"] and "no user or token" in refused["error"], \
            (url, refused)
        resp = await client.post(ROUTE, headers=admin, json={"url": url, "branch": "17.0", "confirm": "acme-main"})
        assert resp.status_code == 400 and SECRET not in resp.text, (url, resp.text)
        # the dialog the same
        resp = await client.post("/api/workspaces/acme/repositories/add", headers=post_as("mario"), json={
            "server": "acme-main", "url": url, "branch": "17.0"})
        assert resp.status_code == 400 and SECRET not in resp.text and "no user or token" in resp.text, url
    assert untouched(instance)
    # the plain forms of ssh are still addresses
    for url in ("git@github.com:acme/x.git", "ssh://git@gitlab.example.com:2222/acme/x.git"):
        workspaceops.check_repository("x", url, "17.0")


def test_check_repository_never_says_a_credential_back():
    for url in WITH_SECRET:
        with pytest.raises(workspaceops.JobFailed, match="not the address") as found:
            workspaceops.check_repository("custom", url, "17.0")
        assert SECRET not in str(found.value), url


def recorded_options(monkeypatch) -> list:
    seen = []
    recorded = workspaceops.clone

    async def clone(job, ws, inst, role, name, url, branch, git_options=()):
        seen.append(tuple(git_options))
        return await recorded(job, ws, inst, role, name, url, branch, git_options)
    monkeypatch.setattr(workspaceops, "clone", clone)
    return seen


async def test_a_token_clones_with_its_own_credentials_only(instance, client, env, monkeypatch):
    """A token never reads a repository with what the machine holds for other customers: no git helper of the
    machine, no ssh (the machine's git key and the deploy keys are kept by address, not by workspace), only the
    instance's or its workspace's own credentials, or none (a public repository). The dialog as before."""
    settings = instance["settings"]
    # the machine's git key and a deploy key of another customer's repository, made on the Addons tab
    for key in (gitcredentials.git_key(settings.credentials_file),
                gitcredentials.deploy_key(settings.credentials_file, "git@github.com:beta/private.git")):
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text("key")
    seen = recorded_options(monkeypatch)
    admin = await token_headers(client, "boss", "admin")
    for url in ("git@github.com:beta/private.git", "ssh://git@github.com/beta/private.git"):
        refused = await call(client, "add_repository", headers=admin, **good(confirm="acme-main", url=url))
        assert "over https" in refused["error"], refused
    assert seen == [] and untouched(instance)
    # https with the workspace's credentials (github.com): its store, the machine's helpers and ssh switched off
    answer = await call(client, "add_repository", headers=admin, **good(confirm="acme-main", wait_seconds=30))
    assert answer["status"] == "success", answer
    assert seen
    for options in seen:
        text = " ".join(options)
        assert options[:2] == ("-c", "credential.helper=") and "credential.helper=store --file=" in text, options
        assert "protocol.ssh.allow=never" in text and "core.sshCommand" not in text and "insteadOf" not in text
    # no credentials of its own: none at all, never the machine's
    gitcredentials.save(settings.credentials_file, {})
    seen.clear()
    answer = await call(client, "add_repository", headers=admin, **good(
        confirm="acme-main", name="public", url="https://github.com/OCA/web.git", wait_seconds=30))
    assert answer["status"] == "success", answer
    assert seen and all(o[:2] == ("-c", "credential.helper=") and "store" not in " ".join(o) for o in seen), seen
    # the dialog: a person's, as before (ssh with the keys of the Addons tab)
    seen.clear()
    resp = await client.post("/api/workspaces/acme/repositories/add", headers=post_as("mario"), json={
        "server": "acme-main", "url": "git@github.com:beta/private.git", "branch": "17.0", "name": "private"})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success" and any("core.sshCommand" in " ".join(o) for o in seen), (job, seen)


@pytest.mark.skipif(not available(), reason="git http-backend is not installed")
async def test_a_token_never_clones_with_the_machines_git_credentials(instance, client, env, tmp_path, monkeypatch):
    """The real code path: the host's git server asks a user and a token; the machine's own git configuration has
    them (a credential helper of the machine's user), the workspace has none. A token's clone gets nothing."""
    settings = instance["settings"]
    gitcredentials.save(settings.credentials_file, {})
    root = tmp_path / "git-root"
    (root / "beta").mkdir(parents=True)
    remote = root / "beta" / "private.git"
    sh("git", "init", "-q", "--bare", "-b", "17.0", str(remote))
    seed = tmp_path / "seed"
    sh("git", "clone", "-q", str(remote), str(seed))
    commit(seed, "__init__.py", "", "another customer's")
    sh("git", "push", "-q", "origin", "HEAD:17.0", cwd=seed)
    monkeypatch.setattr(workspaceops, "clone", REAL_CLONE)
    with GitServer(root, tmp_path / "certs", "integrator", SECRET) as git:
        machine = tmp_path / "machine-git-credentials"
        machine.write_text(f"https://integrator:{SECRET}@{git.host}\n")
        machine.chmod(0o600)
        config = tmp_path / "machine-gitconfig"
        config.write_text(f"[credential]\n\thelper = store --file={machine}\n")
        monkeypatch.setitem(ops._ENV, "GIT_CONFIG_GLOBAL", str(config))
        monkeypatch.setitem(ops._ENV, "GIT_SSL_CAINFO", str(git.ca))
        admin = await token_headers(client, "boss", "admin")
        answer = await call(client, "add_repository", headers=admin, server_name="acme-main",
                            url=git.url("beta/private.git"), branch="17.0", confirm="acme-main", wait_seconds=60)
        log = await call(client, "job_log", headers=admin, job_id=answer["id"])
        asked = list(git.asked)
    assert answer["status"] == "failed", (answer, log)
    assert asked and not any(ok for _, ok in asked), asked
    assert settings.servers["acme-main"].production.repositories == []
    assert SECRET not in str(answer) and SECRET not in str(log)


# --- the re-review of b9f1333..decf3ac ------------------------------------------------------------------------


def test_a_fenced_repository_and_its_git_commands():
    """A repository a token added keeps its fence in the servers file, and every git command on it runs without the
    machine's git configuration (global, system, HOME, askpass) and with https only (no git://, http://, ssh)."""
    from pathlib import Path

    from omniacli.config import Repository, parse_servers, server_to_dict

    repo = Repository("custom", Path("/x"), "17.0", fenced=True)
    argv = repo.git("fetch", "origin")
    assert argv[0] == "env" and argv[-2:] == ["fetch", "origin"]
    head = argv[:argv.index("git")]
    for item in ("GIT_CONFIG_GLOBAL=/dev/null", "GIT_CONFIG_NOSYSTEM=1"):
        assert item in head, argv
    home = next(a for a in head if a.startswith("HOME="))[5:]
    assert Path(home).is_dir() and not any(Path(home).iterdir())
    for name in ("GIT_ASKPASS", "SSH_ASKPASS"):
        assert head[head.index(name) - 1] == "-u", argv
    text = " ".join(argv[argv.index("git"):])
    for option in ("credential.helper=", "protocol.allow=never", "protocol.https.allow=always"):
        assert f"-c {option}" in text, argv
    assert Repository("custom", Path("/x"), "17.0").git("fetch") == ["git", "fetch"]
    # kept in the servers file; an ordinary row as it was
    data = {"type": "odoo", "status": "active", "production": {
        "database": "db", "http_port": 8069, "restart": {"type": "systemd", "service": "odoo"},
        "repositories": [{"name": "custom", "path": "/x", "branch": "17.0", "fenced": True},
                         {"name": "other", "path": "/y", "branch": "17.0"}]}}
    server = parse_servers({"s": data}, None)["s"]
    assert [r.fenced for r in server.production.repositories] == [True, False]
    rows = server_to_dict(server)["production"]["repositories"]
    assert rows[0].get("fenced") is True and "fenced" not in rows[1]


async def test_a_tokens_repository_stays_fenced(instance, client, env):
    """Saved fenced, both roles; bind gives it its own credentials only, even with the machine's keys there; a
    repository of the dialog as before."""
    settings = instance["settings"]
    for key in (gitcredentials.git_key(settings.credentials_file),
                gitcredentials.deploy_key(settings.credentials_file, "git@github.com:acme/odoo-custom.git")):
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text("key")
    admin = await token_headers(client, "boss", "admin")
    answer = await call(client, "add_repository", headers=admin, **good(confirm="acme-main", wait_seconds=30))
    assert answer["status"] == "success", answer
    resp = await client.post("/api/workspaces/acme/repositories/add", headers=post_as("mario"), json={
        "server": "acme-main", "url": URL.replace("odoo-custom", "mine"), "branch": "17.0", "name": "mine"})
    assert (await wait_job(client, resp.json()["job"]))["status"] == "success"
    gitcredentials.bind(settings)
    server = settings.servers["acme-main"]
    for inst in (server.production, server.test):
        tokens, person = inst.repository("custom"), inst.repository("mine")
        assert tokens.fenced and not person.fenced
        text = " ".join(tokens.git_options)
        assert tokens.git_options[:2] == ("-c", "credential.helper=") and "protocol.allow=never" in text
        assert "core.sshCommand" not in text and "insteadOf" not in text
        assert "core.sshCommand" not in " ".join(tokens.git("pull"))
    saved = settings.servers_file.read_text()
    assert saved.count("fenced: true") == 2, saved


@pytest.mark.skipif(not available(), reason="git http-backend is not installed")
async def test_a_later_submodule_of_a_tokens_repository_gets_no_machine_credential(instance, client, env, tmp_path,
                                                                                   monkeypatch):
    """The token adds its own public repository, then pushes a .gitmodules pointing at another customer's private
    repository that only the machine's git configuration reads; update_test pulls it: the submodule is not cloned and
    the git server never sees the machine's credential."""
    settings = instance["settings"]
    gitcredentials.save(settings.credentials_file, {})
    root = tmp_path / "git-root"
    seed = tmp_path / "seed"
    for path in ("acme/custom.git", "beta/private.git"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        sh("git", "init", "-q", "--bare", "-b", "17.0", str(root / path))
    sh("git", "clone", "-q", str(root / "beta" / "private.git"), str(tmp_path / "private-seed"))
    commit(tmp_path / "private-seed", "secret.py", "", "another customer's")
    sh("git", "push", "-q", "origin", "HEAD:17.0", cwd=tmp_path / "private-seed")
    sh("git", "clone", "-q", str(root / "acme" / "custom.git"), str(seed))
    commit(seed, "__init__.py", "", "public")
    sh("git", "push", "-q", "origin", "HEAD:17.0", cwd=seed)
    monkeypatch.setattr(workspaceops, "clone", REAL_CLONE)
    with GitServer(root, tmp_path / "certs", "integrator", SECRET, public=("acme/",)) as git:
        machine = tmp_path / "machine-git-credentials"
        machine.write_text(f"https://integrator:{SECRET}@{git.host}\n")
        machine.chmod(0o600)
        config = tmp_path / "machine-gitconfig"
        config.write_text(f"[credential]\n\thelper = store --file={machine}\n")
        monkeypatch.setitem(ops._ENV, "GIT_CONFIG_GLOBAL", str(config))
        monkeypatch.setitem(ops._ENV, "GIT_SSL_CAINFO", str(git.ca))
        admin = await token_headers(client, "boss", "admin")
        answer = await call(client, "add_repository", headers=admin, server_name="acme-main",
                            url=git.url("acme/custom.git"), branch="17.0", confirm="acme-main", wait_seconds=60)
        assert answer["status"] == "success", answer
        # then a submodule of another customer's private repository
        (seed / ".gitmodules").write_text(f'[submodule "private"]\n\tpath = private\n\turl = {git.url("beta/private.git")}\n')
        private_sha = sh("git", "rev-parse", "HEAD", cwd=tmp_path / "private-seed")
        sh("git", "update-index", "--add", "--cacheinfo", f"160000,{private_sha},private", cwd=seed)
        sh("git", "add", ".gitmodules", cwd=seed)
        sh("git", "commit", "-q", "-m", "a submodule", cwd=seed)
        sh("git", "push", "-q", "origin", "HEAD:17.0", cwd=seed)
        git.asked.clear()
        job = await call(client, "update_test", server_name="acme-main", wait_seconds=60)
        log = await call(client, "job_log", job_id=job["id"])
        asked = list(git.asked)
    test = settings.servers["acme-main"].test.repository("custom")
    assert any(path.startswith("/acme/") for path, _ in asked), asked  # the pull reached the server
    assert any(path.startswith("/beta/") for path, _ in asked), (asked, log)  # and the submodule was tried
    assert not any(ok for _, ok in asked), asked
    assert not (test.path / "private" / "secret.py").exists()
    assert SECRET not in str(job) and SECRET not in str(log)


def test_redaction_of_a_query_and_of_escapes():
    for url in (f"https://github.com/acme/custom.git?access_token={SECRET}",
                f"https://github.com/acme/custom.git#{SECRET}",
                f"https://bot%3A{SECRET}%40github.com/acme/custom.git",
                f"https://bot:{SECRET}%40github.com/acme/custom.git"):
        assert SECRET not in workspaceops.redacted(url), url
        with pytest.raises(workspaceops.JobFailed) as found:
            workspaceops.check_repository("custom", url, "17.0")
        assert SECRET not in str(found.value), url


async def test_no_secret_in_a_refusal_of_a_query(instance, client):
    admin_mcp = await token_headers(client, "boss", "admin")
    for url in (f"https://github.com/acme/custom.git?access_token={SECRET}",
                f"https://bot:{SECRET}%40github.com/acme/custom.git"):
        refused = await call(client, "add_repository", headers=admin_mcp, **good(confirm="acme-main", url=url))
        assert "error" in refused and SECRET not in refused["error"], (url, refused)
        resp = await client.post("/api/workspaces/acme/repositories/add", headers=post_as("mario"), json={
            "server": "acme-main", "url": url, "branch": "17.0"})
        assert resp.status_code == 400 and SECRET not in resp.text, url
    assert untouched(instance)

