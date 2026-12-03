# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The third re-review of the fenced git of the workspaces. The invariant of a deploy key kept by address: given
once, at the first bind after the update, to exactly the workspaces whose repository could be read then with that
address; nothing ever adds a workspace to it afterwards. A server a workspace deleted leaves stays fenced through
the server form; a workspace's name waits only for its own removal; what is put aside goes by itself; a deleted:
scope is never a person's to remove."""

import dataclasses
import logging
import os
import time

from omniacli import gitcredentials
from omniacli.app import create_app
from omniacli.config import server_to_dict

from .conftest import sh
from .test_app import AUTH, HOST, client, wait_job  # noqa: F401
from .test_workspace_git_fence import SSH_URL, a_server_outside, keys
from .test_workspaces import workspaces  # noqa: F401

POST = {"Authorization": AUTH, "Origin": f"http://{HOST}"}
OTHER_URL = "git@github.com:acme/other.git"


def _server(settings, name, path, workspace):
    """A server of workspace with one test repository at path (None: none)."""
    srv = a_server_outside(settings)
    settings.servers.pop("solo")
    first = srv.test.repositories[0]
    srv = dataclasses.replace(srv, name=name, instances={
        "test": dataclasses.replace(srv.test, server=name, repositories=[dataclasses.replace(first, path=path)])})
    settings.servers[name] = srv
    settings.workspaces[workspace].servers.append(name)
    return srv


def _copy(settings, folder, url):
    sh("git", "clone", "-q", str(settings.servers["srv"].test.repositories[0].path), str(folder))
    if url is None:
        sh("git", "remote", "remove", "origin", cwd=folder)
    else:
        sh("git", "remote", "set-url", "origin", url, cwd=folder)
    return folder


def test_a_legacy_key_goes_once_to_the_workspaces_read_with_its_address(workspaces, env, tmp_path,  # noqa: F811
                                                                         monkeypatch):
    """The case table of adopt_deploy_keys."""
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    _, legacy = keys(settings)
    for name in ("w-addr", "w-other", "w-none", "w-gone", "w-storage", "w-later"):
        settings.workspaces[name] = dataclasses.replace(settings.workspaces["beta"], name=name, servers=[])
    sh("git", "remote", "set-url", "origin", OTHER_URL, cwd=settings.servers["srv"].test.repositories[0].path)
    _server(settings, "s-addr", _copy(settings, tmp_path / "addr", SSH_URL), "w-addr")
    _server(settings, "s-other", _copy(settings, tmp_path / "other", OTHER_URL), "w-other")
    _server(settings, "s-none", _copy(settings, tmp_path / "none", None), "w-none")
    _server(settings, "s-gone", tmp_path / "gone", "w-gone")
    _server(settings, "s-storage", _copy(settings, tmp_path / "storage", SSH_URL), "w-storage")
    real = settings.storage_problem
    monkeypatch.setattr(settings, "storage_problem", lambda ws: "not mounted" if ws.name == "w-storage" else real(ws))
    gitcredentials.bind(settings)
    owners = gitcredentials.deploy_key_owners(settings.credentials_file)[legacy.name]
    # read with the address: an owner; another address, no remote, a folder gone, a storage problem: not
    assert owners == ["w-addr"], owners
    for server in ("s-other", "s-none", "s-gone", "s-storage"):
        assert gitcredentials.keys_for(settings, server, SSH_URL) == [], server
    # afterwards: the folder back with the address, the storage mounted, a row added later with the address
    _copy(settings, tmp_path / "gone", SSH_URL)
    monkeypatch.setattr(settings, "storage_problem", real)
    _server(settings, "s-later", _copy(settings, tmp_path / "later", SSH_URL), "w-later")
    gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[legacy.name] == ["w-addr"]
    for server in ("s-gone", "s-storage", "s-later"):
        assert gitcredentials.keys_for(settings, server, SSH_URL) == [], server
    assert not (legacy.parent / "owners-pending.yaml").exists()


async def test_a_server_left_by_a_workspace_stays_fenced_through_its_form(workspaces, client, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    resp = await client.post("/api/workspaces/delete", headers=POST, json={"name": "acme"})
    assert resp.status_code == 200, resp.text
    assert settings.servers["srv"].fenced
    # the form's payload: what server_form posts, no fenced anywhere in it
    form = server_to_dict(settings.servers["srv"])
    form.pop("fenced", None)
    for role in ("production", "test"):
        for row in form[role]["repositories"]:
            row.pop("fenced", None)
    resp = await client.post("/api/servers/save", headers=POST, json={"original": "srv", "name": "srv",
                                                                        "server": form})
    assert resp.status_code == 200, resp.text
    srv = settings.servers["srv"]
    assert srv.fenced
    for inst in srv.instances.values():
        for repo in inst.repositories:
            assert repo.git("pull")[0] == "env", repo
    # a row fenced alone (a token's, on a server of no workspace) keeps it too
    settings.servers["srv"] = dataclasses.replace(srv, fenced=False, instances={
        r: dataclasses.replace(i, repositories=[dataclasses.replace(x, fenced=x.name == "addons")
                                                for x in i.repositories]) for r, i in srv.instances.items()})
    form = server_to_dict(settings.servers["srv"])
    for role in ("production", "test"):
        for row in form[role]["repositories"]:
            row.pop("fenced", None)
    resp = await client.post("/api/servers/save", headers=POST, json={"original": "srv", "name": "srv",
                                                                        "server": form})
    assert resp.status_code == 200, resp.text
    assert {r.name: r.fenced for r in settings.servers["srv"].test.repositories} == {"odoo": False, "addons": True}


def test_a_name_waits_only_for_its_own_removal(tmp_path):
    here = tmp_path / "credentials.yaml"
    folder = gitcredentials.key_dir(here, "beta").parent
    folder.mkdir(parents=True)
    (folder / ".deleted-beta-x-20261202120000").mkdir()
    assert not gitcredentials.pending_removal(here, "beta")
    (folder / ".deleted-beta-2026").mkdir()
    assert not gitcredentials.pending_removal(here, "beta")
    (folder / ".deleted-beta-20261202120000").mkdir()
    assert gitcredentials.pending_removal(here, "beta") == folder / ".deleted-beta-20261202120000"


async def test_the_refusal_names_the_folder(workspaces, client, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    aside = gitcredentials.key_dir(settings.credentials_file, "zeta").parent / ".deleted-zeta-20261202120000"
    aside.mkdir(parents=True)
    resp = await client.post("/api/workspaces/save", headers=POST, json={"name": "zeta", "new": True})
    assert resp.status_code == 400 and str(aside) in resp.json()["error"], resp.text


def test_what_was_put_aside_goes_by_itself(workspaces, env, tmp_path, caplog):  # noqa: F811
    """At the start: a folder aside older than a day removed, a deleted: scope older than 30 days dropped, each
    said in the log; younger ones kept."""
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    folder = gitcredentials.key_dir(settings.credentials_file, "x").parent
    # the young one put aside now: a fixed date became older than a day on 03/12/2026
    old, young = (folder / ".deleted-gone-20261101120000",
                  folder / f".deleted-fresh-{time.strftime('%Y%m%d%H%M%S', time.localtime())}")
    for path in (old, young):
        path.mkdir(parents=True)
    past = time.time() - 2 * 86400
    os.utime(old, (past, past))
    cred = {"github.com": gitcredentials.check("github.com", "bot", "tok")}
    stamp_old = time.strftime("%Y%m%d%H%M%S", time.localtime(time.time() - 31 * 86400))
    stamp_young = time.strftime("%Y%m%d%H%M%S", time.localtime(time.time() - 86400))
    gitcredentials.save(settings.credentials_file, {f"deleted:gone.{stamp_old}": cred,
                                                    f"deleted:fresh.{stamp_young}": cred})
    with caplog.at_level(logging.INFO, logger="omniacli.gitcredentials"):
        create_app(settings)
    assert not old.exists() and young.exists()
    scopes = set(gitcredentials.load(settings.credentials_file))
    assert scopes == {f"deleted:fresh.{stamp_young}"}, scopes
    said = caplog.text
    assert str(old) in said and f"deleted:gone.{stamp_old}" in said, said


async def test_a_deleted_scope_is_never_removed_by_hand(workspaces, client, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    scope = "deleted:acme.20261202120000"
    gitcredentials.save(settings.credentials_file, {scope: {"github.com": gitcredentials.check("github.com", "b", "t")}})
    for route in ("/api/credentials/delete", "/api/credentials/save"):
        resp = await client.post(route, headers=POST, json={"kind": "deleted", "name": "acme.20261202120000",
                                                           "host": "github.com", "username": "u", "token": "t"})
        assert resp.status_code == 400 and "deleted" in resp.json()["error"], (route, resp.text)
    assert scope in gitcredentials.load(settings.credentials_file)
