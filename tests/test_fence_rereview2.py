# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The second re-review of ac37dd2..c9a6578 of the fenced git of the workspaces: a handover never exports a key
kept by address that other workspaces use, a repository with no remote (or not read) never stops the keys of the
others, a workspace deleted is put aside at once and its name waits, the servers it leaves stay fenced, the host of
a move writes the keys it is given, and a key of another workspace is never one of a workspace's."""

import asyncio
import dataclasses
import json

import httpx

from omniacli import gitcredentials
from omniacli.config import Repository

from .conftest import sh
from .test_app import AUTH, HOST, client, wait_job  # noqa: F401
from .test_delegated_scope import HOME_TOKEN, pair  # noqa: F401
from .test_handover import customer, provider  # noqa: F401
from .test_handover_switch import FAR, switch, to_ready  # noqa: F401
from .test_staging_dialog import acme, two  # noqa: F401
from .test_workspace_git_fence import SSH_URL, a_server_outside, keys
from .test_workspaces import workspaces  # noqa: F401

POST = {"Authorization": AUTH, "Origin": f"http://{HOST}"}


def _legacy(credentials_file, url, owners):
    legacy = gitcredentials.deploy_key(credentials_file, url)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(f"legacy of {url}\n")
    found = gitcredentials.deploy_key_owners(credentials_file)
    gitcredentials.write_owners(credentials_file, {**found, legacy.name: owners})
    return legacy


# --- M-A: a handover never exports a key kept by address that other workspaces use ------------------------------


def test_a_handover_exports_the_keys_of_the_workspace_alone(tmp_path):
    here = tmp_path / "credentials.yaml"
    shared = _legacy(here, "git@github.com:shared/x.git", ["acme", "beta"])
    mine = _legacy(here, "git@github.com:acme/mine.git", ["acme"])
    for_handover = gitcredentials.workspace_keys(here, "acme", own_legacy_only=True)
    assert mine.read_text() in for_handover.values() and shared.read_text() not in for_handover.values()
    assert gitcredentials.shared_left_out(here, "acme") == 1
    # a move keeps them (the same machine's provider, the same repositories)
    assert shared.read_text() in gitcredentials.workspace_keys(here, "acme").values()


async def test_a_handover_says_a_shared_key_stays_behind(switch, provider, env):  # noqa: F811
    here = env["settings"].credentials_file
    _legacy(here, SSH_URL, ["acme", "beta"])
    async with switch as c:
        hid = await to_ready(provider, env, c)
        resp = await c.post(f"/api/handover/{hid}/switch", headers=FAR, json={"confirm": "acme-in"})
        job = await wait_job(c, resp.json()["job"])
        assert job["status"] == "success", job["lines"]
    far = provider.far_settings.credentials_file
    assert not gitcredentials.deploy_key(far, SSH_URL, "acme-in").exists()
    text = json.dumps(job)
    assert "1 key over ssh shared with other workspaces at the provider's" in text and "its key" in text, text
    assert "beta" not in text


# --- M-B: a repository with no remote, or not read, never stops the keys of the others ---------------------------


def test_a_repository_with_no_remote_nor_its_folder_never_stops_the_others(workspaces, env, tmp_path):  # noqa: F811
    """An archive's repository whose address was refused (no remote), a folder gone of another workspace: acme
    still gets its key; beta, not read then, joins once when it reads, if it uses that address."""
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    _, legacy = keys(settings)
    srv = settings.servers["srv"]
    sh("git", "remote", "set-url", "origin", SSH_URL, cwd=srv.test.repositories[0].path)
    bare = tmp_path / "no-remote"
    sh("git", "init", "-q", "-b", "main", str(bare))
    srv.instances["production"] = dataclasses.replace(srv.production, repositories=[
        *srv.production.repositories, Repository("from-archive", bare, "main")])
    solo = a_server_outside(settings)
    gone = tmp_path / "beta-copy"
    solo.instances["test"] = dataclasses.replace(solo.test, repositories=[
        dataclasses.replace(solo.test.repositories[0], path=gone)])
    settings.workspaces["beta"].servers.append("solo")
    gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[legacy.name] == ["acme"]
    assert gitcredentials.keys_for(settings, "solo", SSH_URL) == []
    # beta's folder read now, at that address: it joins, once
    sh("git", "clone", "-q", str(srv.test.repositories[0].path), str(gone))
    sh("git", "remote", "set-url", "origin", SSH_URL, cwd=gone)
    gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[legacy.name] == ["acme", "beta"]
    assert gitcredentials.keys_for(settings, "solo", SSH_URL)[0] == legacy


# --- L1: a workspace deleted is put aside at once, and its name waits ---------------------------------------------


async def test_a_workspace_deleted_is_put_aside_at_once_and_its_name_waits(workspaces, client, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {"workspace:beta": {"github.com": gitcredentials.check(
        "github.com", "bot", "tok")}})
    folder = gitcredentials.key_dir(settings.credentials_file, "beta")
    folder.mkdir(parents=True)
    gitcredentials.git_key(settings.credentials_file, "beta").write_text("key")
    # a removal of a former beta still under way: beta cannot be made again until it ends
    aside = folder.parent / ".deleted-beta-20261202120000"
    aside.mkdir()
    resp = await client.post("/api/workspaces/delete", headers=POST, json={"name": "beta"})
    assert resp.status_code == 200, resp.text
    assert "workspace:beta" not in gitcredentials.load(settings.credentials_file)
    assert not folder.exists()
    resp = await client.post("/api/workspaces/save", headers=POST, json={"name": "beta", "new": True})
    assert resp.status_code == 400 and "still being taken away" in resp.json()["error"], resp.text
    aside.rmdir()
    resp = await client.post("/api/workspaces/save", headers=POST, json={"name": "beta", "new": True})
    assert resp.status_code == 200, resp.text
    assert not gitcredentials.git_key(settings.credentials_file, "beta").exists()
    assert "workspace:beta" not in gitcredentials.load(settings.credentials_file)


# --- L2: the servers a workspace deleted leaves stay fenced -----------------------------------------------------


async def test_the_servers_of_a_workspace_deleted_stay_fenced(workspaces, client, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    resp = await client.post("/api/workspaces/delete", headers=POST, json={"name": "acme"})
    assert resp.status_code == 200, resp.text
    assert settings.workspace_of("srv") is None
    for inst in settings.servers["srv"].instances.values():
        for repo in inst.repositories:
            assert repo.fenced and repo.git("pull")[0] == "env", repo
    assert "fenced: true" in settings.servers_file.read_text()


# --- L3: the host of a move writes the keys it is given; a key of another workspace is never one of acme's ---------


async def test_the_host_of_a_move_writes_the_keys_it_is_given(pair, tmp_path):  # noqa: F811
    pair.place(copy_here=False)
    far = pair.far_settings
    far.credentials_file = tmp_path / "far" / "credentials.yaml"
    far.servers["acme-srv"] = far.servers["srv"]
    far.workspaces["acme"].servers.append("acme-srv")
    name = gitcredentials.deploy_key_name(SSH_URL)
    body = {"git_keys": {f"deploy-keys/{name}": "private\n", "../../escape": "x"}}
    headers = {"Authorization": f"Bearer {HOME_TOKEN}", "Accept": "application/json"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pair.far), base_url="http://far.test") as c:
        resp = await c.post("/api/placements/acme/srv/sync", headers=headers, json=body)
        assert resp.status_code == 200, resp.text
        job = pair.far.state.jobs.get(resp.json()["job"])
        for _ in range(100):
            if job.finished_flag:
                break
            await asyncio.sleep(0.05)
    assert job.status == "success", job.lines
    assert gitcredentials.deploy_key(far.credentials_file, SSH_URL, "acme").read_text() == "private\n"
    assert not (tmp_path / "escape").exists()


def test_a_legacy_key_of_beta_alone_is_never_in_acmes_keys(tmp_path):
    here = tmp_path / "credentials.yaml"
    theirs = _legacy(here, "git@github.com:beta/only.git", ["beta"])
    for urls in (None, ["git@github.com:beta/only.git"]):
        assert theirs.read_text() not in gitcredentials.workspace_keys(here, "acme", urls).values()
