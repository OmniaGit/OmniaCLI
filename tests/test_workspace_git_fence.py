# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The git of a workspace's instances is fenced for everyone (Carlo, 02/12/2026: «chiudi per tutti»): every git
command on a repository of a workspace's server (the dialog's, a token's, a scheduled pull, an update, submodules, a
branch switch) reads with the instance's, server's or workspace's own credentials and keys only, or with nothing for
a public repository; never the machine's git configuration, its git key, nor the deploy key another workspace made
for the same address. The machine's own servers (outside the workspaces) as before."""

import dataclasses

import pytest

from omniacli import gitcredentials, ops, workspaceops
from omniacli.config import GIT_FENCE

from .conftest import commit, sh
from .httpsgit import GitServer, available
from .test_app import client, wait_job  # noqa: F401
from .test_workspace_repositories import instance  # noqa: F401
from .test_workspaces import post_as, workspaces  # noqa: F401

REAL_CLONE = workspaceops.clone
SECRET = "machine-s3cr3t-T0KEN"
SSH_URL = "git@github.com:acme/private.git"
HINT = "this repository used the machine's credentials"


def keys(settings):
    """The machine's git key, and the deploy key of SSH_URL made before keys were a workspace's (by address)."""
    made = [gitcredentials.git_key(settings.credentials_file), gitcredentials.deploy_key(settings.credentials_file,
                                                                                         SSH_URL)]
    for key in made:
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text("key")
    return made


def a_server_outside(settings):
    srv = settings.servers["srv"]
    settings.servers["solo"] = dataclasses.replace(srv, name="solo", instances={
        r: dataclasses.replace(i, server="solo", repositories=[dataclasses.replace(x) for x in i.repositories])
        for r, i in srv.instances.items()})
    return settings.servers["solo"]


def test_every_git_command_of_a_workspace_repository_is_fenced(workspaces, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    solo = a_server_outside(settings)
    gitcredentials.bind(settings)
    for repo in settings.servers["srv"].test.repositories:
        argv = repo.git("pull", "--ff-only")
        assert argv[0] == "env" and "GIT_CONFIG_GLOBAL=/dev/null" in argv, argv
        assert tuple(argv[argv.index("git") + 1:][:len(GIT_FENCE)]) == GIT_FENCE, argv
    # the machine's own server: its git as before
    for repo in solo.test.repositories:
        assert repo.git("pull") == ["git", *repo.git_options, "pull"]


def test_never_the_machines_keys_nor_another_workspaces(workspaces, env, tmp_path):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    machine, by_address = keys(settings)
    # beta made its own deploy key for the same address: never acme's
    beta = gitcredentials.deploy_key(settings.credentials_file, SSH_URL, "beta")
    beta.parent.mkdir(parents=True, exist_ok=True)
    beta.write_text("key")
    settings.workspaces["beta"].servers.append("other")  # beta holds an instance with that address too
    text = " ".join(gitcredentials.options_for(settings, "srv", SSH_URL))
    for key in (machine, by_address, beta):
        assert str(key) not in text, text
    assert tuple(gitcredentials.options_for(settings, "srv", SSH_URL)[:len(GIT_FENCE)]) == GIT_FENCE
    # acme's own keys: its deploy key of the address, then its account key; ssh only with them, no ssh config
    own = gitcredentials.deploy_key(settings.credentials_file, SSH_URL, "acme")
    account = gitcredentials.git_key(settings.credentials_file, "acme")
    for key in (own, account):
        key.parent.mkdir(parents=True, exist_ok=True)
        key.write_text("key")
    text = " ".join(gitcredentials.options_for(settings, "srv", SSH_URL))
    assert text.index(str(own)) < text.index(str(account)) and str(machine) not in text and str(beta) not in text
    assert "protocol.ssh.allow=always" in text and "-F /dev/null" in text and "IdentitiesOnly=yes" in text
    # outside the workspaces: as before, no key of OmniaCLI
    a_server_outside(settings)
    assert gitcredentials.options_for(settings, "solo", SSH_URL) == ()


async def test_an_existing_ssh_repository_keeps_its_deploy_key_after_the_update(workspaces, env, tmp_path,  # noqa: F811
                                                                                client):
    """A deploy key made before keys were a workspace's (kept by address): given, the first time OmniaCLI meets it,
    to the workspaces that have a repository at its address, recorded; their pulls keep using it. Another workspace
    typing that address later does not get it: it makes its own."""
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    _, by_address = keys(settings)
    repo = settings.servers["srv"].test.repositories[0]
    sh("git", "remote", "set-url", "origin", SSH_URL, cwd=repo.path)
    gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[by_address.name] == ["acme"]
    pull = " ".join(settings.servers["srv"].test.repositories[0].git("pull", "--ff-only"))
    assert str(by_address) in pull and "protocol.ssh.allow=always" in pull, pull
    # beta, which had no repository there, is refused the key: by the options, by the dialog's key
    settings.workspaces["beta"].servers.append("beta-x")
    assert gitcredentials.keys_for(settings, "beta-x", SSH_URL) == []
    settings.workspaces["beta"].members["eva"] = "admin"
    made = (await client.post("/api/workspaces/beta/git-key", headers=post_as("eva"), json={"url": SSH_URL})).json()
    assert made.get("kind") == "deploy" and made["shared"] == {}, made
    beta_key = gitcredentials.deploy_key(settings.credentials_file, SSH_URL, "beta")
    assert beta_key.is_file() and beta_key != by_address
    gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[by_address.name] == ["acme"]
    assert str(by_address) in " ".join(settings.servers["srv"].test.repositories[0].git_options)


async def test_a_deploy_key_two_workspaces_use_is_shared_by_them_only(workspaces, env, tmp_path, client):  # noqa: F811
    settings = env["settings"]
    settings.credentials_file = tmp_path / "credentials.yaml"
    gitcredentials.save(settings.credentials_file, {})
    other_url = "git@github.com:shared/x.git"
    legacy = gitcredentials.deploy_key(settings.credentials_file, other_url)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("key")
    legacy.with_name(legacy.name + ".pub").write_text("ssh-ed25519 AAAA shared\n")
    solo = a_server_outside(settings)
    folder = tmp_path / "beta-copy"
    sh("git", "clone", "-q", str(solo.test.repositories[0].path), str(folder))
    solo.instances["test"] = dataclasses.replace(solo.test, repositories=[
        dataclasses.replace(solo.test.repositories[0], path=folder)])
    settings.workspaces["beta"].servers.append("solo")
    for path in (settings.servers["srv"].test.repositories[0].path, folder):
        sh("git", "remote", "set-url", "origin", other_url, cwd=path)
    gitcredentials.bind(settings)
    assert gitcredentials.deploy_key_owners(settings.credentials_file)[legacy.name] == ["acme", "beta"]
    for server in ("srv", "solo"):
        assert gitcredentials.keys_for(settings, server, other_url)[0] == legacy
    settings.workspaces["zeta"] = dataclasses.replace(settings.workspaces["beta"], name="zeta", servers=["zeta-x"])
    assert gitcredentials.keys_for(settings, "zeta-x", other_url) == []
    # the panel says it is shared, with how many; the names of the others to the machine's admins only
    shown = (await client.post("/api/workspaces/acme/git-key", headers=post_as("mario"), json={"url": other_url})).json()
    assert shown["public_key"].startswith("ssh-ed25519 AAAA shared") and shown["shared"] == {"others": 1}, shown


async def test_the_dialog_over_ssh_needs_the_workspaces_own_key(instance, client):  # noqa: F811
    settings = instance["settings"]
    keys(settings)
    body = {"server": "acme-main", "url": SSH_URL, "branch": "17.0"}
    resp = await client.post("/api/workspaces/acme/repositories/add", headers=post_as("mario"), json=body)
    assert resp.status_code == 400 and "its key" in resp.json()["error"], resp.text
    assert instance["calls"]["clone"] == []
    # its key, made for the workspace (+ Add a repository › its key): then it is added, with that key only
    made = (await client.post("/api/workspaces/acme/git-key", headers=post_as("mario"), json={"url": SSH_URL})).json()
    assert made.get("kind") == "deploy", made
    own = gitcredentials.deploy_key(settings.credentials_file, SSH_URL, "acme")
    assert own.is_file()
    resp = await client.post("/api/workspaces/acme/repositories/add", headers=post_as("mario"), json=body)
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success", job
    text = " ".join(gitcredentials.options_for(settings, "acme-main", SSH_URL))
    assert str(own) in text and str(gitcredentials.git_key(settings.credentials_file)) not in text
    # the account key of the page (no url) is the workspace's, not the machine's
    account = (await client.post("/api/workspaces/acme/git-key", headers=post_as("mario"), json={})).json()
    assert account.get("kind") == "machine" and gitcredentials.git_key(settings.credentials_file, "acme").is_file()


@pytest.mark.skipif(not available(), reason="git http-backend is not installed")
async def test_the_dialog_and_a_later_pull_never_use_the_machines_credentials(instance, client, env, tmp_path,
                                                                               monkeypatch):
    """The real code path: the host's git server asks a user and a token that only the machine's git configuration
    has. A person's «Add a repository» gets nothing; a repository added with the workspace's credentials that are
    taken away later fails its pull, said in words, and the server never sees the machine's credential."""
    settings = instance["settings"]
    gitcredentials.save(settings.credentials_file, {})
    root = tmp_path / "git-root"
    (root / "acme").mkdir(parents=True)
    remote = root / "acme" / "custom.git"
    sh("git", "init", "-q", "--bare", "-b", "17.0", str(remote))
    seed = tmp_path / "seed"
    sh("git", "clone", "-q", str(remote), str(seed))
    commit(seed, "__init__.py", "", "first")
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
        body = {"server": "acme-main", "url": git.url("acme/custom.git"), "branch": "17.0"}
        resp = await client.post("/api/workspaces/acme/repositories/add", headers=post_as("mario"), json=body)
        job = await wait_job(client, resp.json()["job"])
        assert job["status"] == "failed", job
        assert not any(ok for _, ok in git.asked), git.asked
        # with the workspace's own credentials it is added
        gitcredentials.save(settings.credentials_file, {"workspace:acme": {git.host: gitcredentials.check(
            git.host, "integrator", SECRET)}})
        resp = await client.post("/api/workspaces/acme/repositories/add", headers=post_as("mario"), json=body)
        job = await wait_job(client, resp.json()["job"])
        assert job["status"] == "success", job
        # taken away: the next pull has only the machine's, which it never uses
        gitcredentials.save(settings.credentials_file, {})
        gitcredentials.bind(settings)
        commit(seed, "more.py", "", "second")
        sh("git", "push", "-q", "origin", "HEAD:17.0", cwd=seed)
        git.asked.clear()
        resp = await client.post("/servers/acme-main/test/pull", headers=post_as("mario"))
        assert resp.status_code in (200, 303), resp.text
        found = [j for j in client.app.state.jobs.recent(5) if j.title.startswith("Git pull") and "acme-main/test"
                 in j.instances]
        pulled = await wait_job(client, found[0].id)
        asked = list(git.asked)
    assert pulled["status"] == "failed", pulled
    assert asked and not any(ok for _, ok in asked), asked
    said = " ".join(pulled["lines"]) + " " + str(pulled.get("error"))
    assert HINT in said and "External services › Git credentials" in said, said
    assert SECRET not in said


def test_the_hint_reads_in_italian():
    import json
    from pathlib import Path

    italian = json.loads((Path(__file__).parent.parent / "omniacli" / "i18n" / "it" / "python.json").read_text())
    found = [v for k, v in italian.items() if HINT in k]
    assert found and found[0].startswith("{reason} — questo repository usava le credenziali della macchina: salva le "
                                         "credenziali git del workspace"), found
    assert "Servizi esterni › Credenziali git" in found[0]


def test_readme_says_what_an_admin_does():
    from pathlib import Path

    readme = (Path(__file__).parent.parent / "README.md").read_text()
    assert "machine's own git credentials" in readme and "External services › Git credentials" in readme
