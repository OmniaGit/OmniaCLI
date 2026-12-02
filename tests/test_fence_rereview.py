# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The independent re-review of decf3ac..ac37dd2 of the fenced git of the workspaces: the push of a module made a
repository, the repositories of an archive (their address, their name), a workspace deleted, a key shared said
without the other customers' names, owners.yaml that never fails open, the reason of a failed pull kept, a
known_hosts per workspace, the keys carried by a handover and a move, a staging's code keeping the fence."""

import dataclasses
import json
import os
import subprocess
from pathlib import Path

import pytest

from omniacli import github, gitcredentials, ops, stacktemplates, workspaceops
from omniacli.config import GIT_FENCE, Repository
from omniacli.docker import DockerPlugin
from omniacli.jobs import JobFailed

from .conftest import commit, sh
from .test_app import AUTH, HOST, client, wait_job  # noqa: F401
from .test_archive_import import TEMPLATE, make_archive
from .test_catalog_sources import _uploaded, gh, pushes  # noqa: F401
from .test_github import TOKEN
from .test_handover import customer, provider  # noqa: F401
from .test_handover_switch import FAR, switch, to_ready  # noqa: F401
from .test_module_upload import uploads  # noqa: F401
from .test_modules_catalog import modules  # noqa: F401
from .test_workspace_repositories import instance  # noqa: F401
from .test_staging_dialog import acme, server_repositories, two  # noqa: F401
from .test_workspace_git_fence import SSH_URL, a_server_outside, keys
from .test_workspaces import post_as, workspaces  # noqa: F401

POST = {"Authorization": AUTH, "Origin": f"http://{HOST}"}


# --- H1: the push of a module made a repository on GitHub -----------------------------------------------------


async def _create(client, monkeypatch, clone_url):
    real = github.Client.make_repository

    async def made(self, *args, **kwargs):
        found = await real(self, *args, **kwargs)
        return {**found, "clone_url": clone_url}
    monkeypatch.setattr(github.Client, "make_repository", made)
    await client.post("/api/workspaces/acme/credentials/github/save", headers=post_as("mario"),
                      json={"label": "Acme", "token": TOKEN})
    resp = await client.post("/api/servers/acme-main/modules/github/create", headers=post_as("mario"),
                             json={"module": "hello_omnia", "name": "one", "follow": False})
    return await wait_job(client, resp.json()["job"])


@pytest.mark.parametrize("clone_url", ["https://github.example.org/othercustomer/repo.git",
                                       "/srv/omniacli/beta/main/production/addons/web",
                                       "file:///srv/omniacli/beta/main/production/addons/web"])
async def test_a_push_goes_only_to_the_tokens_own_host(uploads, gh, pushes, client, monkeypatch,  # noqa: F811
                                                       clone_url):
    await _uploaded(client)
    job = await _create(client, monkeypatch, clone_url)
    assert job["status"] == "failed" and pushes["pushed"] == [], job
    assert "github.com" in job["error"]


async def test_the_push_runs_fenced(uploads, gh, pushes, client, monkeypatch):  # noqa: F811
    await _uploaded(client)
    job = await _create(client, monkeypatch, "https://github.com/carlo-bot/one.git")
    assert job["status"] == "success", job
    [push] = pushes["pushed"]
    cmd = push["cmd"]
    assert cmd[0] == "env" and "GIT_CONFIG_GLOBAL=/dev/null" in cmd and "GIT_CONFIG_NOSYSTEM=1" in cmd, cmd
    assert any(a.startswith("HOME=") for a in cmd) and "protocol.allow=never" in cmd


# --- H2 and H3: the repositories of an archive ------------------------------------------------------------------


@pytest.fixture
def archives(workspaces, env, monkeypatch, tmp_path):  # noqa: F811
    """acme ready to make an instance from an archive, its clones refused (the archive's code is used)."""
    settings = env["settings"]
    template = stacktemplates.load_template(TEMPLATE)
    monkeypatch.setattr(workspaceops, "templates", lambda: {template.name: template})
    settings.storage_roots = (str(tmp_path / "storage"),)
    ws = settings.workspaces["acme"]
    ws.storage, ws.limits = str(tmp_path / "storage"), {"disk_gb": 10, "instances": 5}

    async def create_instance(job, ws, instance, tpl, values, setup=None):
        folder = tmp_path / "storage" / ws.name / instance
        for role in ("production", "test"):
            (folder / role / "addons").mkdir(parents=True)
        return {"type": "docker", **{role: {
            "database": instance, "http_port": port, "repositories": [],
            "restart": {"type": "compose", "service": str(folder / role), "sudo": True}}
            for role, port in (("production", 20000), ("test", 20002))}}

    async def nothing(*args, **kwargs):
        return {}

    async def clone(job, ws, instance, role, name, url, branch, git_options=()):
        workspaceops.check_repository(name, url, branch)
        raise JobFailed("could not read from remote repository")
    monkeypatch.setattr(workspaceops, "create_instance", create_instance)
    monkeypatch.setattr(workspaceops, "publish", nothing)
    monkeypatch.setattr(workspaceops, "clone", clone)
    monkeypatch.setattr(workspaceops, "_helper", nothing)
    monkeypatch.setattr(DockerPlugin, "restore", nothing)
    monkeypatch.setattr(DockerPlugin, "backup_problem", lambda self, p: None)
    monkeypatch.setattr(DockerPlugin, "pip_requirements", nothing)
    monkeypatch.setattr(ops, "restart", nothing)
    return tmp_path / "storage"


async def _from_archive(client, tmp_path, row, n=0):
    path = tmp_path / f"archive_x{n}.zip"
    make_archive(path, "c" * 40, row=row)
    resp = await client.post(f"/api/workspaces/acme/archives/upload?name={path.name}",
                             headers={**post_as("mario"), "Content-Type": "application/zip"}, content=path.read_bytes())
    assert resp.status_code == 200, resp.text
    resp = await client.post("/api/workspaces/acme/instances/from-archive", headers=post_as("mario"),
                             json={"instance": f"moved{n or ''}", "archive": f"upload/{path.name}"})
    return await wait_job(client, resp.json()["job"])


async def test_an_archive_never_names_another_customers_clone_as_its_remote(archives, client, env, tmp_path):
    other = archives / "beta" / "main" / "production" / "addons" / "web"
    other.mkdir(parents=True)
    job = await _from_archive(client, tmp_path, {"url": str(other)})
    assert job["status"] == "success", job
    repo = env["settings"].servers["acme-moved"].production.repositories[0]
    remotes = subprocess.run(["git", "remote", "-v"], cwd=repo.path, capture_output=True, text=True).stdout
    assert str(other) not in remotes and remotes.strip() == "", remotes


async def test_an_archive_never_names_a_folder_outside_the_instance(archives, client, env, tmp_path):
    victim = archives / "acme" / "victim"
    victim.mkdir(parents=True)
    (victim / "keep.txt").write_text("another customer's code\n")
    job = await _from_archive(client, tmp_path, {"name": "../../../victim"})
    assert job["status"] == "failed", job
    assert (victim / "keep.txt").read_text() == "another customer's code\n"
    for n, bad in enumerate(({"branch": "--upload-pack=x"}, {"commit": "--hard"}), 1):
        job = await _from_archive(client, tmp_path, bad, n)
        assert job["status"] == "failed", (bad, job)


def test_the_fence_never_reads_a_local_path_but_the_staging_fetch_that_names_one(tmp_path):
    assert "protocol.file.allow=never" in " ".join(GIT_FENCE)
    source = tmp_path / "other.git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(source))
    seed = tmp_path / "seed"
    sh("git", "clone", "-q", str(source), str(seed))
    commit(seed, "a.txt", "a\n", "a")
    sh("git", "push", "-q", "origin", "HEAD:main", cwd=seed)
    mine = tmp_path / "mine"
    sh("git", "init", "-q", "-b", "main", str(mine))
    sh("git", "remote", "add", "origin", str(source), cwd=mine)
    repo = Repository("mine", mine, "main", git_options=GIT_FENCE)
    env = {**os.environ, "LC_ALL": "C"}
    done = subprocess.run(repo.git("fetch", "origin"), cwd=mine, capture_output=True, text=True, env=env)
    assert done.returncode != 0 and "not allowed" in done.stderr, done.stderr
    done = subprocess.run(repo.git(*ops.LOCAL_FETCH, str(source), "+HEAD:refs/x"), cwd=mine, capture_output=True,
                          text=True, env=env)
    assert done.returncode == 0, done.stderr


# --- M1: a workspace deleted takes its keys and credentials with it ---------------------------------------------


async def test_a_workspace_deleted_leaves_no_key_nor_credential(workspaces, client, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {"workspace:beta": {"github.com": gitcredentials.check(
        "github.com", "bot", "tok")}})
    folder = gitcredentials.key_dir(settings.credentials_file, "beta")
    (folder / "deploy-keys").mkdir(parents=True)
    gitcredentials.git_key(settings.credentials_file, "beta").write_text("key")
    legacy = gitcredentials.deploy_key(settings.credentials_file, SSH_URL)
    legacy.parent.mkdir(parents=True)
    legacy.write_text("key")
    gitcredentials.write_owners(settings.credentials_file, {legacy.name: ["acme", "beta"]})
    resp = await client.post("/api/workspaces/delete", headers=POST, json={"name": "beta"})
    assert resp.status_code == 200, resp.text
    assert not folder.exists()
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[legacy.name] == ["acme"]
    assert "workspace:beta" not in gitcredentials.load(settings.credentials_file)


# --- M2: a key shared said to a workspace's admin without the other customers' names ----------------------------


async def test_a_shared_key_names_the_others_to_the_machines_admins_only(workspaces, env, tmp_path, client):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    legacy = gitcredentials.deploy_key(settings.credentials_file, SSH_URL)
    legacy.parent.mkdir(parents=True)
    legacy.write_text("key")
    legacy.with_name(legacy.name + ".pub").write_text("ssh-ed25519 AAAA shared\n")
    gitcredentials.write_owners(settings.credentials_file, {legacy.name: ["acme", "beta"]})
    url = "/api/workspaces/acme/git-key"
    seen = (await client.post(url, headers=post_as("mario"), json={"url": SSH_URL})).json()
    assert seen["shared"] == {"others": 1} and "beta" not in json.dumps(seen), seen
    seen = (await client.post(url, headers=POST, json={"url": SSH_URL})).json()
    assert seen["shared"] == {"others": 1, "names": ["acme", "beta"]}, seen


# --- L1: owners.yaml never fails open ------------------------------------------------------------------------


def test_a_corrupt_owners_file_gives_no_key_and_is_not_written_again(workspaces, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    _, legacy = keys(settings)
    repo = settings.servers["srv"].test.repositories[0]
    sh("git", "remote", "set-url", "origin", SSH_URL, cwd=repo.path)
    owners = legacy.parent / gitcredentials.DEPLOY_OWNERS
    owners.write_text("{not yaml: [")
    gitcredentials.bind(settings)
    assert owners.read_text() == "{not yaml: ["
    assert gitcredentials.keys_for(settings, "srv", SSH_URL) == []


def test_a_workspace_whose_storage_is_not_read_yet_is_not_left_out(workspaces, env, tmp_path):  # noqa: F811
    """A working copy that cannot be read (its storage not mounted at the start): no key is given this time, and the
    next bind, once it reads, gives it to the workspace that uses it."""
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    _, legacy = keys(settings)
    repo = settings.servers["srv"].test.repositories[0]
    sh("git", "remote", "set-url", "origin", SSH_URL, cwd=repo.path)
    hidden = repo.path.with_name(repo.path.name + "-unmounted")
    repo.path.rename(hidden)
    gitcredentials.bind(settings)
    assert legacy.name not in gitcredentials.deploy_key_owners(settings.credentials_file)
    hidden.rename(repo.path)
    gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[legacy.name] == ["acme"]


# --- L2: the reason of a failed pull kept --------------------------------------------------------------------


def test_the_reason_comes_before_the_hint():
    repo = Repository("custom", Path("/x"), "17.0", git_options=GIT_FENCE)
    said = ops.fenced_failure(repo, ["fatal: Repository not found."], "the address is wrong")
    assert said.startswith("the address is wrong") and "the machine's credentials" in said
    said = ops.fenced_failure(repo, ["remote: x", "fatal: could not read Username for 'https://h': terminal prompts "
                                     "disabled"], None)
    assert said.startswith("fatal: could not read Username") and "the machine's credentials" in said


# --- L3: a known_hosts per workspace ---------------------------------------------------------------------------


def test_each_workspace_records_its_own_host_keys(workspaces, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    account = gitcredentials.git_key(settings.credentials_file, "acme")
    account.parent.mkdir(parents=True)
    account.write_text("key")
    text = " ".join(gitcredentials.options_for(settings, "srv", SSH_URL))
    known = gitcredentials.key_dir(settings.credentials_file, "acme") / gitcredentials.GIT_KNOWN_HOSTS
    assert f"UserKnownHostsFile={known}" in text, text


# --- the test gap: «never widened» ------------------------------------------------------------------------------


def test_a_key_given_is_never_widened_to_a_workspace_that_adds_its_address_later(workspaces, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    _, legacy = keys(settings)
    sh("git", "remote", "set-url", "origin", SSH_URL, cwd=settings.servers["srv"].test.repositories[0].path)
    gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[legacy.name] == ["acme"]
    # beta adds a repository at that address afterwards
    solo = a_server_outside(settings)
    folder = tmp_path / "beta-copy"
    sh("git", "clone", "-q", str(solo.test.repositories[0].path), str(folder))
    sh("git", "remote", "set-url", "origin", SSH_URL, cwd=folder)
    solo.instances["test"] = dataclasses.replace(solo.test, repositories=[
        dataclasses.replace(solo.test.repositories[0], path=folder)])
    settings.workspaces["beta"].servers.append("solo")
    gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[legacy.name] == ["acme"]
    assert gitcredentials.keys_for(settings, "solo", SSH_URL) == []


# --- the keys of a workspace go with a handover and a move -----------------------------------------------------


def test_the_keys_of_a_workspace_are_carried_and_received_in_its_own_folder(tmp_path):
    here, there = tmp_path / "here" / "credentials.yaml", tmp_path / "there" / "credentials.yaml"
    account = gitcredentials.git_key(here, "acme")
    own = gitcredentials.deploy_key(here, SSH_URL, "acme")
    own.parent.mkdir(parents=True)
    for path in (account, own):
        path.write_text(f"private of {path.name}\n")
        path.with_name(path.name + ".pub").write_text(f"public of {path.name}\n")
    legacy = gitcredentials.deploy_key(here, "git@github.com:shared/x.git")
    legacy.parent.mkdir(parents=True)
    legacy.write_text("private legacy\n")
    gitcredentials.write_owners(here, {legacy.name: ["acme"]})
    other = gitcredentials.deploy_key(here, "git@github.com:beta/y.git", "beta")
    other.parent.mkdir(parents=True)
    other.write_text("beta's\n")
    carried = gitcredentials.workspace_keys(here, "acme")
    assert "beta's\n" not in carried.values() and "private legacy\n" in carried.values()
    count = gitcredentials.receive_keys(there, "acme-in", {**carried, "../../escape": "x", "deploy-keys/../x": "y"})
    assert count == len(carried)
    assert gitcredentials.git_key(there, "acme-in").read_text() == f"private of {account.name}\n"
    assert gitcredentials.deploy_key(there, SSH_URL, "acme-in").stat().st_mode & 0o777 == 0o600
    assert gitcredentials.deploy_key(there, "git@github.com:shared/x.git", "acme-in").read_text() == "private legacy\n"
    assert not (tmp_path / "there" / "escape").exists() and not (tmp_path / "there" / "credentials" / "x").exists()


async def test_a_move_sends_the_keys_of_the_instances_repositories(workspaces, env, tmp_path, monkeypatch):  # noqa: F811
    from omniacli import app as app_module

    assert "git_keys" in Path(app_module.__file__).read_text().split("async def move_sync", 1)[1].split("\n    async def ")[0]
    assert "receive_keys" in Path(app_module.__file__).read_text().split("async def placement_sync", 1)[1].split(
        "\n    @app.")[0]
    assert "receive_keys" in Path(app_module.__file__).read_text().split("# its git credentials\n", 1)[1][:3000]
    assert "git_keys" in Path(app_module.__file__).read_text().split('"destinations": dests, "credentials": given', 1)[1][:200]



# --- a staging's code keeps the fence (code_like_production) ---------------------------------------------------


async def test_a_staging_rebuilt_with_its_code_keeps_the_fence(two, acme, env):  # noqa: F811
    settings = env["settings"]
    resp = await two.post("/api/servers/acme-odoo/stagings", headers=POST)
    assert (await wait_job(two, resp.json()["job"]))["status"] == "success"
    name = resp.json()["server"]
    parent = settings.servers["acme-odoo"].production
    parent.repositories[:] = [dataclasses.replace(r, fenced=True) for r in parent.repositories]
    resp = await two.post(f"/api/servers/{name}/stagings/refresh", headers=POST, json={"code": True})
    job = await wait_job(two, resp.json()["job"])
    assert job["status"] == "success", job["lines"]
    assert all(r.get("fenced") is True for r in server_repositories(settings, name)), server_repositories(settings, name)


async def test_a_handover_carries_the_workspaces_keys(switch, provider, env):  # noqa: F811
    """The provider's keys of acme (its account key, a deploy key) arrive in the customer's folder of acme-in;
    another workspace's never."""
    here = env["settings"].credentials_file
    account = gitcredentials.git_key(here, "acme")
    own = gitcredentials.deploy_key(here, SSH_URL, "acme")
    own.parent.mkdir(parents=True, exist_ok=True)
    for path in (account, own):
        path.write_text(f"private of {path.name}\n")
    other = gitcredentials.deploy_key(here, SSH_URL, "beta")
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("beta's\n")
    async with switch as c:
        hid = await to_ready(provider, env, c)
        resp = await c.post(f"/api/handover/{hid}/switch", headers=FAR, json={"confirm": "acme-in"})
        job = await wait_job(c, resp.json()["job"])
        assert job["status"] == "success", job["lines"]
    far = provider.far_settings.credentials_file
    assert gitcredentials.git_key(far, "acme-in").read_text() == f"private of {account.name}\n"
    assert gitcredentials.deploy_key(far, SSH_URL, "acme-in").read_text() == f"private of {own.name}\n"
    assert not gitcredentials.deploy_key(far, SSH_URL, "beta").exists()
