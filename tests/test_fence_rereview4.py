# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The fourth re-review of the fenced git of the workspaces: owners.yaml gone after the adoption gives nothing again,
a clone of a fenced server (or of a workspace's) is fenced over the same folders, the start never fails on what was
put aside and ages it by its stamp, and an owners-pending.yaml of before is taken away and said."""

import dataclasses
import logging
import os
import shutil
import time

from omniacli import gitcredentials
from omniacli.app import create_app
from omniacli.config import server_to_dict

from .conftest import sh
from .test_app import AUTH, HOST, client  # noqa: F401
from .test_workspace_git_fence import SSH_URL, a_server_outside, keys
from .test_workspaces import workspaces  # noqa: F401

POST = {"Authorization": AUTH, "Origin": f"http://{HOST}"}


def _stamp(seconds_ago: float) -> str:
    return time.strftime("%Y%m%d%H%M%S", time.localtime(time.time() - seconds_ago))


def _beta_at_the_address(settings, tmp_path):
    solo = a_server_outside(settings)
    folder = tmp_path / "beta-copy"
    sh("git", "clone", "-q", str(solo.test.repositories[0].path), str(folder))
    sh("git", "remote", "set-url", "origin", SSH_URL, cwd=folder)
    solo.instances["test"] = dataclasses.replace(solo.test, repositories=[
        dataclasses.replace(solo.test.repositories[0], path=folder)])
    settings.workspaces["beta"].servers.append("solo")


def test_owners_gone_after_the_adoption_gives_nothing_again(workspaces, env, tmp_path, caplog):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    _, legacy = keys(settings)
    sh("git", "remote", "set-url", "origin", SSH_URL, cwd=settings.servers["srv"].test.repositories[0].path)
    gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[legacy.name] == ["acme"]
    _beta_at_the_address(settings, tmp_path)
    (legacy.parent / gitcredentials.DEPLOY_OWNERS).unlink()
    with caplog.at_level(logging.WARNING, logger="omniacli.gitcredentials"):
        gitcredentials.bind(settings)
    assert not (legacy.parent / gitcredentials.DEPLOY_OWNERS).exists()
    assert gitcredentials.keys_for(settings, "solo", SSH_URL) == []
    assert gitcredentials.keys_for(settings, "srv", SSH_URL) == []
    assert gitcredentials.DEPLOY_OWNERS in caplog.text
    assert (legacy.parent / gitcredentials.ADOPTED).is_file()


def test_an_install_of_before_the_sentinel_with_workspace_keys_is_adopted_already(workspaces, env, tmp_path):  # noqa: F811
    """No sentinel (an install of acf8226 or before) and no owners.yaml, but the folders of the workspaces' keys are
    there: adopted already, nothing given."""
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    _, legacy = keys(settings)
    gitcredentials.key_dir(settings.credentials_file, "acme").mkdir(parents=True)
    sh("git", "remote", "set-url", "origin", SSH_URL, cwd=settings.servers["srv"].test.repositories[0].path)
    gitcredentials.bind(settings)
    assert not (legacy.parent / gitcredentials.DEPLOY_OWNERS).exists()
    assert gitcredentials.keys_for(settings, "srv", SSH_URL) == []


async def test_a_clone_of_a_fenced_server_is_fenced(workspaces, client, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    resp = await client.post("/api/workspaces/delete", headers=POST, json={"name": "acme"})
    assert resp.status_code == 200, resp.text
    form = server_to_dict(settings.servers["srv"])
    form.pop("fenced", None)
    for role in ("production", "test"):
        for row in form[role]["repositories"]:
            row.pop("fenced", None)
    resp = await client.post("/api/servers/save", headers=POST, json={"original": None, "name": "srv-clone",
                                                                        "server": form})
    assert resp.status_code == 200, resp.text
    clone = settings.servers["srv-clone"]
    assert clone.fenced
    for inst in clone.instances.values():
        for repo in inst.repositories:
            assert repo.git("pull")[0] == "env", repo


async def test_a_server_over_a_workspaces_folders_is_fenced(workspaces, client, env, tmp_path):  # noqa: F811
    """A new server whose repository sits in a folder of a workspace's server: fenced, though no workspace holds
    it."""
    settings = env["settings"]
    form = server_to_dict(settings.servers["srv"])
    resp = await client.post("/api/servers/save", headers=POST, json={"original": None, "name": "srv-copy",
                                                                        "server": form})
    assert resp.status_code == 200, resp.text
    assert settings.workspace_of("srv-copy") is None and settings.servers["srv-copy"].fenced


def test_the_start_never_fails_on_what_was_put_aside(workspaces, env, tmp_path, caplog, monkeypatch):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    folder = gitcredentials.key_dir(settings.credentials_file, "x").parent
    folder.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("kept\n")
    (folder / f".deleted-linked-{_stamp(3 * 86400)}").symlink_to(elsewhere)
    (folder / f".deleted-broken-{_stamp(3 * 86400)}").mkdir()
    past = time.time() - 3 * 86400
    for entry in folder.iterdir():
        os.utime(entry, (past, past), follow_symlinks=False)

    def refusing(path, *args, **kwargs):
        if "broken" in str(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)
    real = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", refusing)
    with caplog.at_level(logging.INFO, logger="omniacli.gitcredentials"):
        create_app(settings)
    assert (elsewhere / "keep.txt").read_text() == "kept\n"
    assert "broken" in caplog.text and "Permission denied" in caplog.text


def test_an_aside_folder_is_aged_by_its_stamp(workspaces, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    folder = gitcredentials.key_dir(settings.credentials_file, "x").parent
    old_stamp, young_stamp = folder / f".deleted-a-{_stamp(3 * 86400)}", folder / f".deleted-b-{_stamp(3600)}"
    for path in (old_stamp, young_stamp):
        path.mkdir(parents=True)
    # the mtimes say the opposite: the stamp decides
    past = time.time() - 5 * 86400
    os.utime(young_stamp, (past, past))
    gitcredentials.sweep(settings.credentials_file)
    assert not old_stamp.exists() and young_stamp.exists()


def test_an_owners_pending_file_of_before_is_taken_away_and_said(workspaces, env, tmp_path, caplog):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    folder = gitcredentials.store_dir(settings.credentials_file) / gitcredentials.DEPLOY_KEYS
    folder.mkdir(parents=True)
    (folder / "owners-pending.yaml").write_text("id_ed25519_github_com_acme_private-2c422be4b8:\n- beta\n")
    with caplog.at_level(logging.INFO, logger="omniacli.gitcredentials"):
        create_app(settings)
    assert not (folder / "owners-pending.yaml").exists()
    assert "owners-pending.yaml" in caplog.text and "beta" in caplog.text
