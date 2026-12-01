# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The tools of a machine that holds local copies of external productions (README, MCP interface; REST API): a
database uploaded with upload_backup (or a backup of a server of the workspace) restored into the production of an
existing instance, neutralized, as «Restore a backup» does it (an admin's, confirm = the server's name); production
copied to test (a developer's: it touches test only); the branch of a repository of test switched (a developer's:
production's branch never changes). Each one an MCP tool and a route of /api/v1, in the access log."""

import dataclasses
import json
import zipfile

import pytest

pytest.importorskip("mcp")  # the SDK needs Python 3.10

from omniacli import plugin_api  # noqa: E402
from omniacli.config import Restart, Workspace  # noqa: E402
from omniacli.docker import DockerPlugin  # noqa: E402
from omniacli.odoo import OdooPlugin  # noqa: E402

from .conftest import commit, sh  # noqa: E402
from .test_api_v1 import DEVELOPER, V1, done, error_of, token  # noqa: E402
from .test_app import client, wait_job  # noqa: E402,F401
from .test_copy_production import calls  # noqa: E402
from .test_mcp import HEADERS, call, rpc, token_headers  # noqa: E402
from .test_workspaces import workspaces  # noqa: E402,F401


def odoo_zip(path):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"db_name": "Acme_Prod", "version": "18.0", "major_version": "18.0"}))
        zf.writestr("dump.sql", "--\n-- PostgreSQL database dump\n--\n")
        zf.writestr("filestore/ab/abcdef", b"attachment")
    return path


@pytest.fixture
def restored(workspaces, env, monkeypatch):  # noqa: F811
    """srv of workspace acme; what each restore of the Odoo plugin was asked, in a list."""
    done_ = []

    async def restore(self, job, inst, backup, options):
        done_.append((inst.key, backup.name, options))
    monkeypatch.setattr(OdooPlugin, "restore", restore)
    folder = env["settings"].backup_dir / ".imports" / "acme"
    folder.mkdir(parents=True)
    odoo_zip(folder / "acme.zip")
    return done_


async def tool_names(client, headers):
    return {t["name"] for t in (await rpc(client, "tools/list", headers=headers)).json()["result"]["tools"]}


# --- 1. restore a backup into a production -------------------------------------------------------------------


async def test_restore_into_production_by_mcp(restored, client, env):
    admin = await token_headers(client, "boss", "admin")
    # a developer's token: not listed, and refused when called anyway
    assert "restore_into_production" not in await tool_names(client, HEADERS)
    assert "restore_into_production" in await tool_names(client, admin)
    refused = await call(client, "restore_into_production", server_name="srv", file="acme.zip", confirm="srv")
    assert "needs an MCP token with role admin" in refused["error"] and restored == []
    # the production's name typed, as for every production tool
    refused = await call(client, "restore_into_production", headers=admin, server_name="srv", file="acme.zip")
    assert "confirm" in refused["error"] and restored == []
    answer = await call(client, "restore_into_production", headers=admin, server_name="srv", file="acme.zip",
                        confirm="srv", wait_seconds=30)
    assert answer["status"] == "success", answer
    assert answer["instances"] == ["srv/production"] and answer["source"] == "mcp: token boss"
    # into production, from the workspace's import area, neutralized whatever the last dialog said
    assert restored == [("srv/production", "acme.zip", {"neutralize": True, "reset_passwords": False,
                                                         "load_only": False})]
    # a backup of a server of the workspace (backup_of), its test's too
    folder = env["settings"].backup_dir / "srv" / "test"
    folder.mkdir(parents=True)
    odoo_zip(folder / "DB_test_20261201_100000.zip")
    answer = await call(client, "restore_into_production", headers=admin, server_name="srv",
                        file="DB_test_20261201_100000.zip", backup_of="srv/test", confirm="srv", wait_seconds=30)
    assert answer["status"] == "success" and restored[-1][:2] == ("srv/production", "DB_test_20261201_100000.zip")
    for args, said in (({"file": "nope.zip"}, "No file nope.zip"), ({"file": "../x.zip"}, "file:"),
                       ({"file": "acme.zip", "backup_of": "other"}, "a server of workspace acme"),
                       ({"file": "acme.zip", "server_name": "nope"}, "No active server nope")):
        result = await call(client, "restore_into_production", headers=admin,
                            **{"server_name": "srv", "confirm": "srv", **args})
        assert said in result["error"], (args, result)
    # a server of no workspace: no import area
    env["settings"].workspaces["acme"] = dataclasses.replace(env["settings"].workspaces["acme"], servers=[])
    refused = await call(client, "restore_into_production", headers=admin, server_name="srv", file="acme.zip",
                         confirm="srv")
    assert "not an instance of a workspace" in refused["error"]
    assert len(restored) == 2
    # every call in the access log (NIS 2)
    entries = client.app.state.access_log.recent()
    assert sum(e["detail"] == "tools/call restore_into_production" for e in entries) >= 3


async def test_restore_into_production_never_a_ci_token(restored, client):
    ci = await token(client, "ci-bot", "admin", ci=True)
    refused = await call(client, "restore_into_production", headers={**HEADERS, **ci}, server_name="srv",
                         file="acme.zip", confirm="srv")
    assert "a CI token never acts on the production of srv" in refused["error"] and restored == []


async def test_restore_into_production_by_rest(restored, client, env):
    url = f"{V1}/instances/srv/production/restore"
    error_of(await client.post(url, headers=DEVELOPER, json={"file": "acme.zip", "confirm": "srv"}),
             403, "production_level_required")
    admin = await token(client, "boss", "admin")
    error_of(await client.post(url, headers=admin, json={"file": "acme.zip"}), 400, "confirm_required")
    error_of(await client.post(url, headers=admin, json={"file": "nope.zip", "confirm": "srv"}), 400, "refused")
    assert restored == []
    resp = await client.post(url, headers=admin, json={"file": "acme.zip", "confirm": "srv"})
    assert resp.status_code == 202, resp.text
    job = await done(client, admin, resp.json()["job"]["id"])
    assert job["status"] == "success" and job["source"] == "api: token boss", job
    assert restored == [("srv/production", "acme.zip", {"neutralize": True, "reset_passwords": False,
                                                         "load_only": False})]
    assert any(e["detail"].startswith(f"POST {url}") and e.get("status") == 202
               for e in client.app.state.access_log.recent())


async def test_restore_into_production_a_token_of_neutralized_copies(restored, client, env):
    """A token marked «only neutralized copies» (UX-019): neutralize=false refused, by MCP and REST, in the access
    log; neutralized it restores. Another admin token may ask neutralize=false."""
    charles = await token(client, "charles", "admin", neutralized_only=True)
    assert env["settings"].token_neutralized_only("charles")
    refused = await call(client, "restore_into_production", headers={**HEADERS, **charles}, server_name="srv",
                         file="acme.zip", confirm="srv", neutralize=False)
    assert "neutralized_only: The token charles" in refused["error"] and restored == []
    url = f"{V1}/instances/srv/production/restore"
    error_of(await client.post(url, headers=charles, json={"file": "acme.zip", "confirm": "srv", "neutralize": False}),
             403, "neutralized_only")
    assert restored == []
    assert sum("refused, neutralized copies only: restore_into_production" in e["detail"]
               for e in client.app.state.access_log.recent()) == 2
    answer = await call(client, "restore_into_production", headers={**HEADERS, **charles}, server_name="srv",
                        file="acme.zip", confirm="srv", wait_seconds=30)
    assert answer["status"] == "success" and restored[-1][2]["neutralize"] is True, answer
    boss = await token_headers(client, "boss", "admin")
    answer = await call(client, "restore_into_production", headers=boss, server_name="srv", file="acme.zip",
                        confirm="srv", neutralize=False, wait_seconds=30)
    assert answer["status"] == "success" and restored[-1][2]["neutralize"] is False, answer


# --- 2. production copied to test ----------------------------------------------------------------------------


async def test_copy_production_to_test_by_mcp(workspaces, client, env):  # noqa: F811
    viewer = await token_headers(client, "viewer-bot", "user")
    assert "copy_production_to_test" in await tool_names(client, HEADERS)
    assert "role developer" in (await call(client, "copy_production_to_test", headers=viewer,
                                           server_name="srv"))["error"]
    assert "share, copy or none" in (await call(client, "copy_production_to_test", server_name="srv",
                                                filestore="half"))["error"]
    # a developer's token, no confirm: test only is replaced
    answer = await call(client, "copy_production_to_test", server_name="srv", filestore="none", wait_seconds=30)
    assert answer["status"] == "success", answer
    assert answer["title"] == "Copy production to test srv (new backup without filestore)"
    done_ = calls(env)
    assert done_[0].startswith("backup -c ") and " --no-filestore DB_production " in done_[0]
    assert done_[1] == "stop odoo-test" and " DB_test " in done_[2] and done_[-1] == "start odoo-test"
    # production is read (its backup), never stopped, restored or restarted
    assert not any("odoo-production" in c for c in done_)
    assert all(" DB_test " in c for c in done_ if c.startswith("restore"))
    env["calls"].unlink()
    answer = await call(client, "copy_production_to_test", server_name="srv", filestore="copy", wait_seconds=30)
    assert answer["status"] == "success" and answer["title"].endswith("(new backup)"), answer
    assert sum(e["detail"] == "tools/call copy_production_to_test" for e in client.app.state.access_log.recent()) >= 3


async def test_copy_production_to_test_by_rest(workspaces, client, env):  # noqa: F811
    url = f"{V1}/instances/srv/test/copy-production"
    viewer = await token(client, "viewer-bot", "user")
    error_of(await client.post(url, headers=viewer, json={}), 403, "read_only_token")
    error_of(await client.post(url, headers=DEVELOPER, json={"filestore": "half"}), 422, "invalid_request")
    resp = await client.post(url, headers=DEVELOPER, json={"filestore": "none"})
    assert resp.status_code == 202, resp.text
    job = await done(client, DEVELOPER, resp.json()["job"]["id"])
    assert job["status"] == "success" and job["instances"] == ["srv/production", "srv/test"], job
    assert not any("odoo-production" in c for c in calls(env))
    # a server without test: nothing to copy into
    env["settings"].servers["srv"].instances.pop("test")
    error_of(await client.post(url, headers=DEVELOPER, json={}), 404, "not_found")


def test_the_filestore_choice_reaches_both_types(env):
    """The tool's filestore (the Docker dialog's share, copy, none) as each type's copy takes it."""
    srv = env["settings"].servers["srv"]
    odoo_action = next(a for a in OdooPlugin().actions() if a.id == "copy-production")
    expect = {"share": (True, False), "copy": (False, False), "none": (False, True)}
    for mode, (share, no_filestore) in expect.items():
        params = odoo_action.prepare(srv, plugin_api.copy_params(mode))
        assert (params["share_filestore"], params["no_filestore"], params["backup"]) == (share, no_filestore, "")
    compose = {r: dataclasses.replace(i, restart=Restart("compose", f"/srv/{r}")) for r, i in srv.instances.items()}
    docker_action = next(a for a in DockerPlugin().actions() if a.id == "copy-production")
    for mode in expect:
        assert docker_action.prepare(dataclasses.replace(srv, instances=compose),
                                     plugin_api.copy_params(mode)) == {"filestore": mode}


# --- 3. the branch of a repository of test -------------------------------------------------------------------


def feature_branch(env, tmp_path) -> str:
    """A branch feature on the remote of addons, one commit ahead of main."""
    work = tmp_path / "feature-work"
    sh("git", "clone", "-q", "-b", "main", str(env["remotes"]["addons"]), str(work))
    sha = commit(work, "feature.txt", "feature\n", "a feature to try on test")
    sh("git", "push", "-q", "origin", "HEAD:feature", cwd=work)
    return sha


def heads(env) -> dict:
    srv = env["settings"].servers["srv"]
    return {r: (i.repository("addons").branch, sh("git", "rev-parse", "HEAD", cwd=i.repository("addons").path))
            for r, i in srv.instances.items()}


async def test_switch_test_branch_by_mcp(workspaces, client, env, tmp_path):  # noqa: F811
    sha = feature_branch(env, tmp_path)
    before = heads(env)
    viewer = await token_headers(client, "viewer-bot", "user")
    assert "role developer" in (await call(client, "switch_test_branch", headers=viewer, server_name="srv",
                                           repository="addons", branch="feature"))["error"]
    for args, said in (({"repository": "nope"}, "no repository nope"), ({"branch": "../x"}, "not a branch name"),
                       ({"server_name": "nope"}, "No active server nope")):
        result = await call(client, "switch_test_branch",
                            **{"server_name": "srv", "repository": "addons", "branch": "feature", **args})
        assert said in result["error"], (args, result)
    answer = await call(client, "switch_test_branch", server_name="srv", repository="addons", branch="feature",
                        wait_seconds=30)
    assert answer["status"] == "success", answer
    assert answer["instances"] == ["srv/test"] and answer["result"]["branch"] == "feature"
    assert "update_test" in answer["result"]["next"]
    now = heads(env)
    assert now["test"] == ("feature", sha)
    # production: its branch and its commit as they were, in the servers file too
    assert now["production"] == before["production"]
    saved = env["settings"].servers_file.read_text()
    assert "feature" in saved and saved.count("branch: main") == 2  # production's odoo and addons
    # a branch the remote lacks: the job fails, test stays where it was
    answer = await call(client, "switch_test_branch", server_name="srv", repository="addons", branch="missing",
                        wait_seconds=30)
    assert answer["status"] == "failed" and heads(env) == now
    assert sum(e["detail"] == "tools/call switch_test_branch" for e in client.app.state.access_log.recent()) >= 4


async def test_switch_test_branch_by_rest(workspaces, client, env, tmp_path):  # noqa: F811
    sha = feature_branch(env, tmp_path)
    before = heads(env)
    url = f"{V1}/instances/srv/test/repositories/addons/branch"
    viewer = await token(client, "viewer-bot", "user")
    error_of(await client.post(url, headers=viewer, json={"branch": "feature"}), 403, "read_only_token")
    error_of(await client.post(f"{V1}/instances/srv/test/repositories/nope/branch", headers=DEVELOPER,
                               json={"branch": "feature"}), 404, "not_found")
    resp = await client.post(url, headers=DEVELOPER, json={"branch": "feature"})
    assert resp.status_code == 202, resp.text
    job = await done(client, DEVELOPER, resp.json()["job"]["id"])
    assert job["status"] == "success", job
    assert heads(env) == {"production": before["production"], "test": ("feature", sha)}


async def test_switch_test_branch_never_on_a_shared_clone(workspaces, client, env):  # noqa: F811
    """A test whose repository is production's own folder: switching it would move production, refused."""
    settings = env["settings"]
    srv = settings.servers["srv"]
    prod_addons = srv.production.repository("addons")
    test = srv.test
    shared = [dataclasses.replace(r, path=prod_addons.path) if r.name == "addons" else r for r in test.repositories]
    srv.instances["test"] = dataclasses.replace(test, repositories=shared)
    before = sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=prod_addons.path)
    result = await call(client, "switch_test_branch", server_name="srv", repository="addons", branch="test")
    assert "production's own folder" in result["error"]
    assert sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=prod_addons.path) == before


async def test_a_workspace_token_reaches_its_own_only(workspaces, client, env):  # noqa: F811
    settings = env["settings"]
    settings.workspaces["beta"] = Workspace("beta", members={"eva": "admin"}, servers=[])
    from .test_workspaces import post_as

    made = (await client.post("/api/workspaces/beta/tokens/save", headers=post_as("eva"), json={
        "name": "beta-bot", "role": "developer", "new": True})).json()
    other = {**HEADERS, "Authorization": f"Bearer {made['token']}"}
    for tool, args in (("copy_production_to_test", {}), ("switch_test_branch", {"repository": "addons",
                                                                                  "branch": "main"})):
        assert "No active server srv" in (await call(client, tool, headers=other, server_name="srv", **args))["error"]
