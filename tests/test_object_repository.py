# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Repository (omniacli/objects/repository), on real git repositories:
the clone's actions, the working copies', what is proposed."""
import base64
from types import SimpleNamespace

import pytest
import yaml

from omniacli import buildsources, ops
from omniacli.config import ConfigError
from omniacli.objects.repository import RepositoryType
from omniacli.objects.repository.known import propose
from omniacli.objects.services import Declared, Use, WorkingCopy

from .conftest import PASSWORD, clone, commit, sh
from .test_app import HOST as SELF
from .test_app import client, wait_job  # noqa: F401 - client is a fixture
from .test_ops import push_change

HOST = "https://git.example.com"
ODOO = f"{HOST}/odoo.git"
LINES = [{"name": "main", "production": "main", "test": "test", "develop": "dev"}]


def as_user(name):
    return {"Authorization": "Basic " + base64.b64encode(f"{name}:{PASSWORD}".encode()).decode(),
            "Origin": f"http://{SELF}"}


@pytest.fixture
def hosted(env, monkeypatch):
    """The servers' working copies with an https remote, that git reaches
    in the test's folder; the users with an email."""
    home = env["tmp"] / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(f'[url "file://{env["tmp"]}/"]\n\tinsteadOf = {HOST}/\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    monkeypatch.setattr(ops, "_ENV", {**{k: v for k, v in ops._ENV.items() if k != "GIT_CONFIG_GLOBAL"},
                                      "HOME": str(home)})
    for role in ("production", "test"):
        for name in ("odoo", "addons"):
            sh("git", "remote", "set-url", "origin", f"{HOST}/{name}.git", cwd=env["tmp"] / role / name)
    env["settings"].emails.update(admin="ann@example.com", dev="dan@example.com")
    return env


@pytest.fixture
async def repo(hosted, client):  # noqa: F811
    """The object odoo, and what calls its actions."""
    push_change(hosted, "odoo", "test", "t.txt")
    sh("git", "push", "-q", "origin", "HEAD:dev", cwd=hosted["tmp"] / "dev_odoo_test_t.txt")
    push_change(hosted, "odoo", "dev", "d.txt")

    async def call(action, what="run", user="admin", part="", **values):
        resp = await client.post(f"/api/objects/repository/odoo/{action}/{what}", headers=as_user(user),
                                 json={"part": part, "values": values})
        data = resp.json()
        if what == "run" and "job" in data:
            return await wait_job(client, data["job"])
        return {**data, "code": resp.status_code}

    done = await client.post("/api/objects/repository/save", headers=as_user("admin"),
                             json={"name": "odoo", "data": {"url": ODOO, "lines": LINES}})
    assert done.status_code == 200, done.text
    remote = hosted["remotes"]["odoo"]
    return SimpleNamespace(call=call, env=hosted, client=client, remote=remote, tmp=hosted["tmp"],
                           on_remote=lambda b: sh("git", "rev-parse", b, cwd=remote))


def texts(done):
    return "\n".join(line["text"] for line in done["lines"])


@pytest.mark.parametrize("data, error", [
    ({"url": "git@host:a/b.git"}, "is not an https:// address"),
    ({"url": "https://user:token@host/a.git"}, "no user or token"),
    ({"url": ODOO, "lines": [{"name": "a"}]}, "no branch"),
    ({"url": ODOO, "lines": [{"name": "a", "production": "x"}, {"name": "b", "test": "x"}]},
     "the branch x is already the production of a"),
    ({"url": ODOO, "lines": [{"name": "a", "production": "--all"}]}, "is not a branch name"),
    ({"url": ODOO, "folders": [{"path": "here"}]}, "not the full path"),
])
def test_what_a_repository_refuses(data, error):
    with pytest.raises(ConfigError, match=error):
        RepositoryType().parse("odoo", data)


def test_the_data_come_back_as_given():
    kind = RepositoryType()
    repo = kind.parse("odoo", {"url": ODOO, "lines": [*LINES, {}], "folders": [{"path": "/srv/odoo"}]})
    assert kind.to_dict(repo) == {"url": ODOO, "folders": [{"path": "/srv/odoo"}], "lines": [
        {"name": "main", "production": "main", "test": "test", "develop": ["dev"]}]}
    assert kind.parse("odoo", kind.to_dict(repo)) == repo
    assert [repo.role_of(b) for b in ("dev", "test", "main", "other")] == ["developer", "admin", "admin", "admin"]


async def test_a_merge_waits_here_until_a_push_sends_it(repo):
    before = repo.on_remote("test")
    # no clone yet: a simulation does not make it
    done = await repo.call("merge", "simulate", sources=["dev"], into="test")
    assert done["possible"] and "no clone of it yet" in texts(done)
    assert (await repo.call("fetch"))["status"] == "success"
    done = await repo.call("merge", "simulate", sources=["dev"], into="test")
    assert "dev: 1 new commits for test" in texts(done) and "No conflict" in texts(done)
    job = await repo.call("merge", sources=["dev"], into="test")
    assert job["status"] == "success", job
    made = job["result"]["outputs"]["commit"]
    assert repo.on_remote("test") == before != made
    page = await repo.client.get("/objects/repository/odoo", headers=as_user("viewer"))
    assert "Merged here, not pushed" in page.text and made[:10] in page.text and "New branch" not in page.text
    # a develop branch is a developer's to push, a test one an admin's
    assert (await repo.call("push", "simulate", user="dev", branch="test"))["code"] == 403
    done = await repo.call("push", "simulate", branch="test")
    assert done["possible"] and "1 commits sent to test" in texts(done) and done["outputs"] == {"commit": made}
    assert (await repo.call("push", branch="test"))["status"] == "success"
    assert repo.on_remote("test") == made
    assert "Merged here, not pushed" not in (await repo.client.get("/objects/repository/odoo",
                                                                   headers=as_user("admin"))).text
    done = await repo.call("compare", "simulate", user="viewer", branch="dev", base="test")
    assert "0 commits of dev are not in test" in texts(done)


async def test_a_merge_is_signed_by_who_runs_it(repo):
    push_change(repo.env, "odoo", "test", "other.txt")
    job = await repo.call("merge", sources=["dev"], into="test")
    clone_at = buildsources.mirror_path(repo.env["settings"].builds_dir, ODOO)
    made = job["result"]["outputs"]["commit"]
    assert sh("git", "log", "-1", "--format=%an <%ae>", made, cwd=clone_at) == "admin <ann@example.com>"
    repo.env["settings"].emails.clear()
    done = await repo.call("merge", "simulate", sources=["dev"], into="test")
    assert "admin has no email" in done["error"]


async def test_a_conflict_and_a_branch_that_moved_stop_before_anything_is_sent(repo):
    push_change(repo.env, "odoo", "test", "same.txt", "ours\n")
    push_change(repo.env, "odoo", "dev", "same.txt", "theirs\n")
    await repo.call("fetch")
    before = repo.on_remote("test")
    done = await repo.call("merge", "simulate", sources=["dev"], into="test")
    assert not done["possible"] and "same.txt" in texts(done)
    job = await repo.call("merge", sources=["dev"], into="test")
    assert job["status"] == "failed" and "same.txt" in job["error"]
    job = await repo.call("merge", sources=["dev"], into="main")
    assert job["status"] == "success"
    push_change(repo.env, "odoo", "main", "meanwhile.txt")
    moved = repo.on_remote("main")
    done = await repo.call("push", "simulate", branch="main")
    assert not done["possible"] and "moved on there" in texts(done)
    assert (await repo.call("push", branch="main"))["status"] == "failed"
    assert (repo.on_remote("test"), repo.on_remote("main")) == (before, moved)


async def test_branches_and_tags(repo):
    await repo.call("fetch")
    job = await repo.call("branch", name="rel_1", start="test")
    assert job["status"] == "success" and repo.on_remote("rel_1") == repo.on_remote("test")
    assert not (await repo.call("branch", "simulate", name="rel_1", start="dev"))["possible"]
    done = await repo.call("branch", "simulate", name="--x", start="dev")
    assert "is not a branch name" in done["error"] if "error" in done else not done["possible"]
    assert (await repo.call("tag", name="v1", commit="test"))["status"] == "success"
    assert repo.on_remote("v1^{commit}") == repo.on_remote("test")
    assert (await repo.call("tag", name="v1", commit="dev"))["status"] == "failed"
    assert (await repo.call("tag", user="dev", name="v2", commit="dev"))["code"] == 403


async def test_a_working_copy_is_pulled_committed_and_pushed(repo):
    folder = repo.tmp / "test" / "odoo"
    part = str(folder)
    done = await repo.call("pull", "simulate", part=part, user="dev")
    assert "1 commits to pull" in texts(done) and "This folder is the code of srv" in texts(done)
    assert sh("git", "rev-parse", "HEAD", cwd=folder) != repo.on_remote("test")
    job = await repo.call("pull", part=part, user="dev")
    assert job["status"] == "success" and job["instances"] == [f"folder/{folder}", "srv/test"]
    assert sh("git", "rev-parse", "HEAD", cwd=folder) == repo.on_remote("test")
    # a commit of the files chosen, as they are named; the others stay
    (folder / "base.txt").write_text("changed\n")
    (folder / "new, file.txt").write_text("new\n")
    (folder / "left.txt").write_text("left\n")
    fields = await repo.client.get(f"/objects/repository/odoo/commit/fields?part={part}", headers=as_user("dev"))
    assert "new, file.txt (new)" in fields.text and "base.txt (changed)" in fields.text
    values = {"message": "Two files", "files": ["base.txt", "new, file.txt"]}
    done = await repo.call("commit", "simulate", part=part, user="dev", **values)
    assert "1 other files stay not committed" in texts(done)
    assert (await repo.call("commit", part=part, user="dev", **values))["status"] == "success"
    assert sh("git", "log", "-1", "--format=%an %ae %s", cwd=folder) == "dev dan@example.com Two files"
    assert sh("git", "status", "--porcelain", cwd=folder) == "?? left.txt"
    refused = await repo.call("commit", part=part, user="dev", message="x", files=["../../etc/passwd"])
    assert "is not a value of the list" in refused["error"]
    # its branch is the test one: an admin sends it
    assert (await repo.call("push-copy", part=part, user="dev"))["code"] == 403
    done = await repo.call("push-copy", "simulate", part=part)
    assert "1 commits sent to test" in texts(done)
    assert (await repo.call("push-copy", part=part))["status"] == "success"
    assert repo.on_remote("test") == sh("git", "rev-parse", "HEAD", cwd=folder)


async def test_a_folder_with_changes_keeps_its_branch(repo):
    folder = repo.tmp / "production" / "odoo"
    part = str(folder)
    (folder / "base.txt").write_text("changed\n")
    done = await repo.call("switch", "simulate", part=part, branch="main")
    assert not done["possible"] and "not committed" in texts(done)
    # production pulls want a clean folder too
    assert not (await repo.call("pull", "simulate", part=part))["possible"]
    sh("git", "checkout", "-q", "base.txt", cwd=folder)
    sh("git", "fetch", "-q", cwd=folder)
    done = await repo.call("switch", "simulate", part=part, branch="dev")
    assert "srv/production expects main" in texts(done)
    assert (await repo.call("switch", part=part, branch="dev"))["status"] == "success"
    assert sh("git", "branch", "--show-current", cwd=folder) == "dev"
    page = await repo.client.get("/objects/repository/odoo", headers=as_user("admin"))
    assert "srv/production expects the branch main" in page.text
    assert not (await repo.call("pull", "simulate", part=part))["possible"]


async def test_a_folder_added_by_hand(repo):
    mine = clone(repo.remote, repo.tmp / "mine", "dev")
    other = clone(repo.env["remotes"]["addons"], repo.tmp / "other", "main")
    sh("git", "remote", "set-url", "origin", ODOO, cwd=mine)
    sh("git", "remote", "set-url", "origin", f"{HOST}/addons.git", cwd=other)
    data = {"url": ODOO, "lines": LINES, "folders": [{"path": str(p)} for p in (mine, other, repo.tmp / "none")]}
    done = await repo.client.post("/api/objects/repository/save", headers=as_user("admin"),
                                  json={"original": "odoo", "name": "odoo", "data": data})
    assert done.status_code == 200, done.text
    page = (await repo.client.get("/objects/repository/odoo", headers=as_user("admin"))).text
    assert "it is not a working copy of this repository" in page and "the folder does not exist" in page
    commit(mine, "m.txt", "m\n", "mine")
    # its branch is a develop one: a developer sends it
    assert (await repo.call("push-copy", part=str(mine), user="dev"))["status"] == "success"
    assert repo.on_remote("dev") == sh("git", "rev-parse", "HEAD", cwd=mine)
    assert (await repo.call("pull", "simulate", part=str(other))).get("code") != 200 \
        or not (await repo.call("pull", "simulate", part=str(other)))["possible"]


async def test_the_list_is_proposed_from_what_is_there_and_saved_once_confirmed(hosted, client):  # noqa: F811
    hosted["settings"].builds_file.write_text(yaml.safe_dump({"app": {
        "build_on": ["builder"], "steps": ["C:\\make.exe"], "results": "*.exe", "repositories": {
            "app": {"url": f"{HOST}/app.git", "branch": "2026", "dev_branches": ["dev_2026"]}}}}))
    head = as_user("admin")
    page = await client.get("/objects/repository?found=1", headers=head)
    assert page.status_code == 200 and "Proposed" in page.text
    assert (await client.get("/api/objects/repository", headers=head)).json() == {"objects": []}
    done = await client.post("/api/objects/repository/found", headers=head, json={"names": ["app", "odoo"]})
    assert done.json() == {"ok": True, "saved": ["app", "odoo"]}
    found = {o["name"]: o for o in (await client.get("/api/objects/repository", headers=head)).json()["objects"]}
    assert found["app"]["lines"] == [{"name": "2026", "production": "2026", "test": "2026_candidate",
                                      "develop": ["dev_2026"]}]
    assert found["odoo"]["lines"] == [{"name": "main", "production": "main", "test": "test"}]
    page = (await client.get("/objects/repository?found=1", headers=head)).text
    assert 'value="addons"' in page and 'value="odoo"' not in page
    # in use: not deleted; the same address twice: refused
    done = await client.post("/api/objects/repository/app/delete", headers=head)
    assert "recipe app" in done.json()["error"]
    done = await client.post("/api/objects/repository/save", headers=head,
                             json={"name": "again", "data": {"url": f"{HOST}/ODOO"}})
    assert "odoo is this repository already" in done.json()["error"]
    assert (await client.post("/api/objects/repository/found", headers=as_user("dev"),
                              json={"names": ["addons"]})).status_code == 403


def test_the_stage_of_a_branch_is_the_one_written_or_said_by_its_name():
    def copy(url, *used, why=""):
        return WorkingCopy(f"/srv/{url.rsplit('/', 1)[-1]}{len(used)}", "x", url=url, why=why, used=list(used))
    found, skipped = propose(
        [Declared("flow f", f"{HOST}/a/one.git")],
        [copy(f"{HOST}/b/one.git", Use("s/production", "s", "production", "18.0"),
              Use("t/test", "t", "test", "18.0_test", parent="s"), Use("d/test", "d", "develop", "try", parent="s"),
              # of no production server here: by its name
              Use("u/test", "u", "test", "19.0"), Use("v/test", "v", "test", "ann_dev_19.0"),
              Use("w/test", "w", "test", "20.0_candidate"), Use("x/test", "x", "test", "staging-1")),
         copy("", Use("z/production", "z", "production", "x"), why="no remote origin")], {})
    assert [f.name for f in found] == ["one", "b-one"]
    assert "lines" not in found[0].data
    assert found[1].data["lines"] == [
        {"name": "18.0", "production": "18.0", "test": "18.0_test", "develop": ["try"]},
        {"name": "19.0", "production": "19.0", "develop": ["ann_dev_19.0"]},
        {"name": "20.0", "test": "20.0_candidate"}, {"name": "staging-1", "test": "staging-1"}]
    assert found[1].notes[:3] == ["staging-1: test, as the server x that follows it; check it",
                                  "line 19.0: test to fill in", "line 20.0: production, develop to fill in"]
    assert skipped == ["/srv/1 (z/production): no remote origin"]
