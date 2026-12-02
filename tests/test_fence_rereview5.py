# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The fifth re-review of the fenced git of the workspaces: the form's Test of a fenced server (and a draft added
over fenced folders) runs fenced, the sentinel of the adoption is written first and for an install that has only
owners.yaml, and a key kept by address that appears after the adoption is nobody's."""

import logging

import pytest

from omniacli import gitcredentials, ops
from omniacli.config import server_to_dict

from .conftest import sh
from .test_app import AUTH, HOST, client  # noqa: F401
from .test_mcp import call, token_headers
from .test_workspace_git_fence import SSH_URL, keys
from .test_workspaces import workspaces  # noqa: F401

POST = {"Authorization": AUTH, "Origin": f"http://{HOST}"}


def _form(settings, name):
    form = server_to_dict(settings.servers[name])
    form.pop("fenced", None)
    for role in ("production", "test"):
        for row in form[role]["repositories"]:
            row.pop("fenced", None)
    return form


@pytest.fixture
def ls_remotes(monkeypatch):
    seen = []
    capture = ops.capture

    async def recording(cmd, *args, **kwargs):
        if "ls-remote" in [str(c) for c in cmd]:
            seen.append([str(c) for c in cmd])
        return await capture(cmd, *args, **kwargs)
    monkeypatch.setattr(ops, "capture", recording)
    return seen


async def test_the_forms_test_of_a_fenced_server_runs_fenced(workspaces, client, env, tmp_path,  # noqa: F811
                                                             ls_remotes):
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    resp = await client.post("/api/workspaces/delete", headers=POST, json={"name": "acme"})
    assert resp.status_code == 200, resp.text
    for name, original in (("srv", "srv"), ("srv-clone", None)):
        ls_remotes.clear()
        resp = await client.post("/api/servers/check", headers=POST, json={
            "name": name, "original": original, "server": _form(settings, "srv")})
        assert resp.status_code == 200, resp.text
        assert ls_remotes and all(cmd[0] == "env" and "GIT_CONFIG_GLOBAL=/dev/null" in cmd for cmd in ls_remotes), \
            (name, ls_remotes)


async def test_a_draft_over_fenced_folders_is_fenced(workspaces, client, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    form = _form(settings, "srv")
    admin = await token_headers(client, "boss", "admin")
    answer = await call(client, "add_draft_server", headers=admin, server_name="srv-draft",
                        production=form["production"], test=form["test"])
    assert "error" not in answer or not answer["error"], answer
    assert settings.servers["srv-draft"].fenced


def test_the_sentinel_is_written_for_an_install_with_owners_only(workspaces, env, tmp_path):  # noqa: F811
    """49a9441..acf8226 wrote owners.yaml and no sentinel: the next bind writes it."""
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    _, legacy = keys(settings)
    gitcredentials.write_owners(settings.credentials_file, {legacy.name: ["acme"]})
    assert not (legacy.parent / gitcredentials.ADOPTED).exists()
    gitcredentials.bind(settings)
    assert (legacy.parent / gitcredentials.ADOPTED).is_file()


def test_a_key_kept_by_address_that_appears_after_the_adoption_is_nobodys(workspaces, env, tmp_path,  # noqa: F811
                                                                          caplog):
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    _, first = keys(settings)
    gitcredentials.bind(settings)
    assert (first.parent / gitcredentials.ADOPTED).is_file()
    # a legacy key put there afterwards, for the address acme's repository uses
    late_url = "git@github.com:acme/late.git"
    late = gitcredentials.deploy_key(settings.credentials_file, late_url)
    late.write_text("key")
    sh("git", "remote", "set-url", "origin", late_url, cwd=settings.servers["srv"].test.repositories[0].path)
    with caplog.at_level(logging.INFO, logger="omniacli.gitcredentials"):
        gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[late.name] == []
    assert gitcredentials.keys_for(settings, "srv", late_url) == []
    assert late.name in caplog.text
