# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Server as an object (omniacli/objects/server), and the operations it
shares with the buttons (serverops.py), on real git repositories."""
import asyncio
import base64

import pytest

from omniacli import serverops
from omniacli.jobs import JobFailed, JobManager
from omniacli.plugin_api import ActionRefused

from .conftest import PASSWORD, commit, fake_backups_are, sh
from .test_app import HOST, client, wait_job  # noqa: F401 - client is a fixture
from .test_ops import push_change


def as_user(name):
    return {"Authorization": "Basic " + base64.b64encode(f"{name}:{PASSWORD}".encode()).decode(),
            "Origin": f"http://{HOST}"}


@pytest.fixture
def call(client, monkeypatch):  # noqa: F811
    """An action of the server srv: checked, or run to its end."""
    async def state(self_or_instance, *_):
        return "active"
    monkeypatch.setattr("omniacli.ops.service_state", state)

    async def call(action, what="run", user="admin", part="", **values):
        resp = await client.post(f"/api/objects/server/srv/{action}/{what}", headers=as_user(user),
                                 json={"part": part, "values": values})
        data = resp.json()
        if what == "run" and "job" in data:
            return await wait_job(client, data["job"])
        return {**data, "code": resp.status_code}
    return call


def texts(done):
    return "\n".join(line["text"] for line in done["lines"])


def calls(env):
    return env["calls"].read_text().splitlines() if env["calls"].exists() else []


async def test_a_server_is_listed_where_it_is_kept(client, call):  # noqa: F811
    head = as_user("viewer")
    found = (await client.get("/api/objects/server", headers=head)).json()["objects"]
    assert [(o["name"], o["workspace"]) for o in found] == [("srv", "main")]
    page = (await client.get("/objects/server", headers=as_user("admin"))).text
    assert 'href="/config"' in page and 'id="object-new"' not in page
    # what the pages' scripts call is on them, for a type kept elsewhere too
    assert "const omniaPost" in page
    page = (await client.get("/objects/server/srv", headers=head)).text
    assert page.index("const omniaPost") < page.index("await omniaPost") and "omniaObjectForm = " not in page
    assert 'data-object-action="restart"' in page and 'href="/servers/srv"' in page and "running" in page
    # what a user may not do has no button, and is refused
    assert 'data-object-action="backup"' not in page and 'data-object-action="merge"' not in page
    assert (await call("backup", user="viewer", part="test"))["code"] == 403
    assert (await call("merge", user="dev"))["code"] == 403
    assert 'data-object-action="merge"' in (await client.get("/objects/server/srv", headers=as_user("admin"))).text
    # made, changed and deleted on its own page
    for path, body in (("save", {"name": "x", "data": {}}), ("srv/delete", {})):
        done = await client.post(f"/api/objects/server/{path}", headers=as_user("admin"), json=body)
        assert done.status_code == 400 and "on its own page: /config" in done.json()["error"]


async def test_the_service_is_asked_as_by_its_buttons(env, call):
    done = await call("restart", "simulate", user="viewer", part="test")
    assert done["possible"] and "srv/test is running: it is restarted" in texts(done) and calls(env) == []
    job = await call("restart", user="viewer", part="test")
    assert (job["status"], job["title"], job["instances"]) == ("success", "Restart srv/test", ["srv/test"])
    assert job["result"]["object"] == {"type": "server", "name": "srv", "action": "restart", "part": "test"}
    assert calls(env)[-1].endswith("odoo-test")
    assert "is cut off" in texts(await call("stop", "simulate", part="test"))
    assert (await call("restart", part=""))["error"] == "Restart is for a part of the server"
    assert (await call("restart", part="none"))["error"] == "srv has no none"
    assert (await call("explode", part="test"))["code"] == 404


async def test_a_pull_says_who_shares_the_folder_and_holds_it(env, call):
    push_change(env, "odoo", "test", "t.txt")
    done = await call("pull", "simulate", user="dev", part="test")
    assert "odoo (test): 1 commits to pull" in texts(done) and "after a restart" in texts(done)
    # another server with the same folder
    settings = env["settings"]
    test = settings.instance("srv", "test")
    test.repositories[0].path  # the shared one
    production = settings.instance("srv", "production")
    kept, production.repositories = production.repositories, [*production.repositories, test.repositories[0]]
    done = await call("pull", "simulate", part="test", repositories=["odoo"])
    assert "odoo: the same folder as srv/production" in texts(done) and "addons" not in texts(done)
    production.repositories = kept
    (test.repositories[1].path / "base.txt").write_text("mine\n")
    job = await call("pull", user="dev", part="test", repositories=["odoo"])
    assert job["status"] == "success" and job["title"] == "Git pull srv/test (odoo)"
    assert "is not a value of the list" in (await call("pull", part="test", repositories=["none"]))["error"]


async def test_two_servers_never_pull_a_folder_together(env, tmp_path):
    """The folder is held by every pull, whoever starts it."""
    jobs = JobManager(tmp_path / "held")
    test = env["settings"].instance("srv", "test")
    op = serverops.pull(test)
    assert op.holds == [f"folder/{r.path}" for r in test.repositories]
    running, go = asyncio.Event(), asyncio.Event()

    async def slow(job):
        running.set()
        await go.wait()
    first = jobs.submit("first", ["other/test"], "test", slow, holds=op.holds)
    await running.wait()
    second = op.start(jobs, "test")
    await asyncio.sleep(0.05)
    assert second.status == "queued" and "same folder" in second.lines[0]
    go.set()
    await jobs.wait(second)
    assert (first.status, second.status) == ("success", "success")
    # shown and kept as before: the folder is no instance
    assert second.instances == ["srv/test"] and second.servers == ["srv"]
    assert "holds" not in (tmp_path / "held" / f"{second.id}.json").read_text()


async def test_a_backup_gives_its_file_and_a_restore_takes_it(env, call, monkeypatch):
    fake_backups_are(env["settings"].instance("srv", "test").options.venv_bin)
    done = await call("backup", "simulate", user="dev", part="test")
    assert done["possible"] and "free there" in texts(done)
    job = await call("backup", user="dev", part="test")
    assert job["status"] == "success", job
    name = job["result"]["outputs"]["backup"]
    assert job["result"]["file"] == name and job["result"]["download"].endswith(name)
    assert (await call("restore", user="dev", part="test", backup=name))["code"] == 403
    assert "not one of the choices" in (await call("restore", part="test", backup="gone.zip"))["error"]
    plugin = env["settings"].instance("srv", "test").plugin
    loaded = []

    async def restore(self, job, instance, path, options):
        loaded.append((instance.key, path.name))
    monkeypatch.setattr(type(plugin), "restore", restore)
    monkeypatch.setattr(type(plugin), "backup_problem", lambda self, path: None)
    done = await call("restore", "simulate", part="test", backup=name)
    assert done["possible"] and "is lost" in texts(done) and not loaded
    assert (await call("restore", part="test", backup=name))["status"] == "success"
    assert loaded == [("srv/test", name)]


async def test_a_production_is_replaced_only_by_its_typed_name(env, monkeypatch):
    settings = env["settings"]
    production = settings.instance("srv", "production")
    folder = serverops.backup_folder(settings, production)
    folder.mkdir(parents=True)
    (folder / "a.zip").write_bytes(b"zip")
    monkeypatch.setattr(type(production.plugin), "backup_problem", lambda self, path: None)
    word = serverops.confirm_word(production)
    assert word and serverops.confirm_word(settings.instance("srv", "test")) == ""
    with pytest.raises(ActionRefused, match=f"Type {word}"):
        serverops.restore(settings, production, {"backup": "a.zip"})
    assert serverops.restore(settings, production, {"backup": "a.zip", "confirm": word}).keys == ["srv/production"]
    with pytest.raises(serverops.NotThere):
        serverops.restore(settings, production, {"backup": "b.zip", "confirm": word})


async def test_a_merge_is_told_before(env, call):
    push_change(env, "odoo", "test", "t.txt")
    test, production = (env["tmp"] / role / "odoo" for role in ("test", "production"))
    sh("git", "pull", "-q", "origin", "test", cwd=test)
    head = sh("git", "rev-parse", "HEAD", cwd=production)
    done = await call("merge", "simulate")
    assert done["possible"], texts(done)
    assert "odoo: 1 commits into main, and pushed" in texts(done) and "  " in texts(done)
    assert "addons: nothing new for main" in texts(done) and "A backup of srv/production first" in texts(done)
    # the same file changed on both sides
    push_change(env, "odoo", "main", "t.txt", "theirs\n")
    done = await call("merge", "simulate")
    assert not done["possible"] and "odoo: conflict in t.txt" in texts(done)
    assert sh("git", "rev-parse", "HEAD", cwd=production) == head and not sh("git", "status", "--porcelain",
                                                                          cwd=production)
    # a commit of the test copy its remote has not
    commit(test, "local.txt", "x\n", "not pushed")
    assert "push the test branch first" in texts(await call("merge", "simulate"))


async def test_the_plugin_s_actions_are_the_server_s(client, call):  # noqa: F811
    page = (await client.get("/objects/server/srv", headers=as_user("admin"))).text
    # one with a dialog of its own is on the server's page only
    assert "x-odoo-pip-cli" in page and "x-odoo-update" not in page
    done = await call("x-odoo-pip-install", "simulate", part="test", packages="openpyxl")
    assert done["possible"] and "the packages written?" in texts(done)
    assert not (await call("x-odoo-pip-install", "simulate", part="test", packages="--evil"))["possible"]
    assert "Not a Python package" in (await call("x-odoo-pip-install", part="test", packages="--evil"))["error"]


async def test_a_job_that_fails_before_its_end_gives_nothing(env, call, monkeypatch):
    async def broken(job, instance, only=None):
        raise JobFailed("no network")
    monkeypatch.setattr("omniacli.ops.pull", broken)
    job = await call("pull", part="test")
    assert job["status"] == "failed" and job["result"]["outputs"] == {}
