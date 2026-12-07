# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Servers as environments: a stage and a parent, and the split of the
servers that hold a production and a test (docs/environments.md)."""

import asyncio
import base64

import httpx
import pytest
import yaml

from omniacli import cli, environments, gitcredentials
from omniacli.schedules import load_schedules
from omniacli.app import create_app
from omniacli.config import ConfigError, check_parents, load_servers, parse_servers, parse_settings, server_to_dict

from .conftest import BasicAsSession, PASSWORD, USER_HASH

HOST = "localhost"


def auth(user="admin"):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{PASSWORD}".encode()).decode(),
            "Origin": f"http://{HOST}"}


def inst(repos=("odoo",), db="db"):
    return {"database": db, "odoo_config": f"/{db}.conf", "log_file": f"/{db}.log", "venv_bin": "/b",
            "restart": {"type": "initd", "service": f"odoo-{db}"},
            "repositories": [{"name": n, "path": f"/{db}/{n}", "branch": "x"} for n in repos]}


def parsed(data):
    servers = parse_servers(data)
    check_parents(servers)
    return servers


# --- the model -----------------------------------------------------------------


def test_a_server_written_before_stages_keeps_what_it_was():
    servers = parsed({"a": {"production": inst(), "test": inst(db="t")}, "b": {"test": inst()},
                      "c": {"production": inst()}})
    assert [(s.stage, s.parent) for s in servers.values()] == [("production", None), ("test", None),
                                                                ("production", None)]
    # a pair of before is still read (a workspace's servers keep it)
    assert set(servers["a"].instances) == {"production", "test"}


def test_stage_and_parent():
    servers = parsed({"acme": {"production": inst()},
                      "acme-test": {"stage": "test", "parent": "acme", "test": inst(db="t")},
                      "acme-dev": {"stage": "develop", "parent": "acme", "test": inst(db="d")}})
    assert servers["acme-dev"].stage == "develop" and servers["acme-dev"].parent == "acme"
    assert server_to_dict(servers["acme-test"])["parent"] == "acme"
    assert "stage" not in server_to_dict(servers["acme"])
    assert "parent" not in server_to_dict(servers["acme"])
    # written and read again: the same
    again = parsed({n: server_to_dict(s) for n, s in servers.items()})
    assert [(s.stage, s.parent) for s in again.values()] == [(s.stage, s.parent) for s in servers.values()]


@pytest.mark.parametrize("data, message", [
    ({"x": {"stage": "staging", "production": inst()}}, "stage must be one of"),
    ({"x": {"stage": "production", "parent": "y", "production": inst()}}, "a production has no parent"),
    ({"x": {"stage": "production", "test": inst()}}, "under 'production'"),
    ({"x": {"stage": "develop", "production": inst()}}, "under 'test'"),
    ({"x": {"stage": "test", "parent": "x", "test": inst()}}, "another server's name"),
])
def test_what_a_stage_refuses(data, message):
    with pytest.raises(ConfigError, match=message):
        parse_servers(data)


def test_a_parent_is_a_production_of_the_file():
    with pytest.raises(ConfigError, match="no server gone"):
        parsed({"t": {"stage": "test", "parent": "gone", "test": inst()}})
    with pytest.raises(ConfigError, match="is a test server, not a production"):
        parsed({"a": {"stage": "test", "test": inst()}, "t": {"stage": "develop", "parent": "a", "test": inst()}})


def test_server_test_reaches_the_only_test_server(tmp_path):
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "servers.yaml").write_text(yaml.safe_dump({"servers": {
        "acme": {"production": inst()},
        "acme-test": {"stage": "test", "parent": "acme", "test": inst(db="t")},
        "acme-dev": {"stage": "develop", "parent": "acme", "test": inst(db="d")},
        "solo": {"production": inst(db="s")}}}))
    settings = parse_settings({"auth": {"users": {"admin": USER_HASH}}, "backup_dir": str(tmp_path / "b"),
                               "jobs_dir": str(tmp_path / "j"), "servers_file": "servers.yaml"}, base_dir=conf)
    assert [c.name for c in settings.children("acme")] == ["acme-dev", "acme-test"]
    # what another machine, a schedule there or an MCP client named before the split
    assert settings.instance("acme", "test").key == "acme-test/test"
    assert settings.instance("acme-test", "test").key == "acme-test/test"
    assert settings.instance("solo", "test") is None
    # a develop server is not a test: two tests, or none, is no answer
    settings.servers["acme-test"].stage = "develop"
    assert settings.instance("acme", "test") is None


# --- the web -------------------------------------------------------------------


@pytest.fixture
async def client(tmp_path):
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "servers.yaml").write_text(yaml.safe_dump({"servers": {
        "acme": {"production": inst()},
        "acme-test": {"stage": "test", "parent": "acme", "test": inst(db="t")}}}))
    settings = parse_settings({
        "auth": {"users": {"admin": USER_HASH}},
        "backup_dir": str(tmp_path / "backups"), "jobs_dir": str(tmp_path / "jobs"),
        "servers_file": "servers.yaml",
    }, base_dir=conf)
    app = create_app(settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(app)),
                                 base_url=f"http://{HOST}") as c:
        c.settings = settings
        yield c


async def test_a_production_with_test_servers_is_not_deleted(client):
    resp = await client.post("/api/servers/delete", headers=auth(), json={"name": "acme"})
    assert resp.status_code == 409 and "acme-test" in resp.json()["error"]
    assert (await client.post("/api/servers/delete", headers=auth(), json={"name": "acme-test"})).status_code == 200
    assert (await client.post("/api/servers/delete", headers=auth(), json={"name": "acme"})).status_code == 200


async def test_the_form_keeps_stage_and_parent_and_a_rename_moves_the_children(client):
    data = server_to_dict(client.settings.servers["acme-test"])
    del data["stage"], data["parent"]  # the form does not send them
    resp = await client.post("/api/servers/save", headers=auth(),
                             json={"original": "acme-test", "name": "acme-test", "server": data})
    assert resp.status_code == 200, resp.text
    kept = client.settings.servers["acme-test"]
    assert (kept.stage, kept.parent) == ("test", "acme")
    data = server_to_dict(client.settings.servers["acme"])
    resp = await client.post("/api/servers/save", headers=auth(),
                             json={"original": "acme", "name": "acme2", "server": data})
    assert resp.status_code == 200, resp.text
    assert client.settings.servers["acme-test"].parent == "acme2"
    on_disk = yaml.safe_load(client.settings.servers_file.read_text())["servers"]
    assert on_disk["acme-test"]["parent"] == "acme2"


async def test_the_form_makes_one_environment_with_its_stage_and_production(client):
    page = (await client.get("/config/new", headers=auth())).text
    assert 'id="stage"' in page and '"productions": ["acme"]' in page
    # the production's own form does not offer itself
    assert '"productions": []' in (await client.get("/config/acme/edit", headers=auth())).text
    dev = {"type": "odoo", "stage": "develop", "parent": "acme", "test": inst(db="d")}
    resp = await client.post("/api/servers/save", headers=auth(), json={"original": None, "name": "acme-dev",
                                                                       "server": dev})
    assert resp.status_code == 200, resp.text
    saved = client.settings.servers["acme-dev"]
    assert (saved.stage, saved.parent, saved.status) == ("develop", "acme", "draft")
    assert sorted(c.name for c in client.settings.children("acme")) == ["acme-dev", "acme-test"]
    for bad, message in [({**dev, "parent": "nope"}, "no server nope"),
                         ({**dev, "parent": "acme-test"}, "production"),
                         ({"type": "odoo", "stage": "test", "production": inst(db="p")}, "under 'test'"),
                         ({"type": "odoo", "production": inst(db="p"), "test": inst(db="q")}, "not both")]:
        resp = await client.post("/api/servers/save", headers=auth(), json={"original": None, "name": "x",
                                                                           "server": bad})
        assert resp.status_code in (400, 409) and message in resp.json()["error"], (bad, resp.text)
    # production made a test server while it has children: refused
    data = {**server_to_dict(client.settings.servers["acme-test"])}
    prod = {"type": "odoo", "stage": "test", "test": inst()}
    resp = await client.post("/api/servers/save", headers=auth(), json={"original": "acme", "name": "acme",
                                                                       "server": prod})
    assert resp.status_code in (400, 409) and "production" in resp.json()["error"], resp.text
    assert data["parent"] == "acme"


async def test_the_old_name_of_the_test_reaches_the_test_server(client):
    resp = await client.get("/api/servers/acme/test/backups", headers=auth())
    assert resp.status_code == 200
    assert (await client.get("/api/servers/nope/test/backups", headers=auth())).status_code == 404


def test_a_test_server_has_the_credentials_of_its_production():
    cred = gitcredentials.check("github.com", "omnia", "tok")
    own = gitcredentials.check("gitlab.com", "me", "mine")
    found = {"server:acme": {cred.host: cred}, "server:acme-test": {own.host: own}}
    assert set(gitcredentials.merged(found, "acme-test", None, "acme")) == {"github.com", "gitlab.com"}
    assert set(gitcredentials.merged(found, "acme-test", None)) == {"gitlab.com"}


# --- the split -----------------------------------------------------------------


def machine(tmp_path, workspace_server=False):
    conf = tmp_path / "conf"
    conf.mkdir()
    # its test an Odoo OmniaCLI starts itself: its log and pid in the logs folder, named after it
    started = {**inst(("odoo",), db="t"), "restart": {"type": "process"}}
    del started["log_file"]
    servers = {"acme": {"status": "active", "type": "odoo", "production": inst(("odoo", "plm")),
                        "test": started},
               "acme-test": {"production": inst(db="other")},
               "solo": {"production": inst(db="s")}}
    if workspace_server:
        servers["ws-erp"] = {"production": inst(db="w"), "test": inst(db="wt")}
        (conf / "workspaces.yaml").write_text(yaml.safe_dump({"workspaces": {"ws": {
            "label": "WS", "servers": ["ws-erp"], "members": {}}}}))
    (conf / "servers.yaml").write_text(yaml.safe_dump({"servers": servers}))
    (conf / "schedules.yaml").write_text(yaml.safe_dump({"schedules": {
        "nightly": {"cron": "0 2 * * *", "instance": "acme/test", "pull": True},
        "prod": {"cron": "0 3 * * *", "instance": "acme/production", "pull": True}}}))
    (conf / "groups.yaml").write_text(yaml.safe_dump({"lists": {"servers": [
        {"name": "Customers", "members": ["acme", "solo"]}, {"name": "Tests", "members": ["*-test"]}]}}))
    backups = tmp_path / "backups"
    (backups / "acme" / "test").mkdir(parents=True)
    (backups / "acme" / "test" / "one.zip").write_text("zip")
    (backups / "acme" / "production").mkdir(parents=True)
    (backups / "solo" / "test").mkdir(parents=True)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "acme_test.log").write_text("log")
    (logs / "acme_test.log.1").write_text("old")
    (logs / "acme_test.pid").write_text("4242\n")
    config = conf / "omniacli.yaml"
    config.write_text(yaml.safe_dump({
        "auth": {"users": {"admin": USER_HASH}}, "backup_dir": str(backups),
        "jobs_dir": str(tmp_path / "jobs"), "servers_file": "servers.yaml"}))
    return config


def test_the_split_says_first_and_changes_nothing(tmp_path):
    config = machine(tmp_path)
    before = (config.parent / "servers.yaml").read_text()
    done = environments.split(cli.load_settings(config))
    # acme-test is taken: the test of acme is acme-test-2
    assert [(s.server, s.child) for s in done] == [("acme", "acme-test-2")]
    assert (config.parent / "servers.yaml").read_text() == before
    assert (tmp_path / "backups" / "acme" / "test" / "one.zip").exists()


def test_the_split(tmp_path):
    config = machine(tmp_path, workspace_server=True)
    settings = cli.load_settings(config)
    done = environments.split(settings, apply=True)
    assert [(s.server, s.child) for s in done] == [("acme", "acme-test-2")]
    conf = config.parent
    servers = yaml.safe_load((conf / "servers.yaml").read_text())["servers"]
    assert list(servers) == ["acme", "acme-test-2", "acme-test", "solo", "ws-erp"]
    assert "test" not in servers["acme"] and servers["acme"]["stage"] == "production"
    assert servers["acme-test-2"]["stage"] == "test" and servers["acme-test-2"]["parent"] == "acme"
    assert servers["acme-test-2"]["test"]["database"] == "t" and "production" not in servers["acme-test-2"]
    # a workspace's server keeps its pair
    assert set(servers["ws-erp"]) == {"production", "test"}
    schedules = yaml.safe_load((conf / "schedules.yaml").read_text())["schedules"]
    assert schedules["nightly"]["instance"] == "acme-test-2/test"
    assert schedules["prod"]["instance"] == "acme/production"
    assert set(load_schedules(conf / "schedules.yaml")) == {"nightly", "prod"}
    groups = yaml.safe_load((conf / "groups.yaml").read_text())["lists"]["servers"]
    assert groups[0]["members"] == ["acme", "acme-test-2", "solo"] and groups[1]["members"] == ["*-test"]
    assert (tmp_path / "backups" / "acme-test-2" / "test" / "one.zip").read_text() == "zip"
    assert not (tmp_path / "backups" / "acme" / "test").exists()
    assert (tmp_path / "backups" / "acme" / "production").is_dir()
    assert (tmp_path / "logs" / "acme-test-2_test.log").read_text() == "log"
    assert (tmp_path / "logs" / "acme-test-2_test.log.1").read_text() == "old"
    assert (tmp_path / "logs" / "acme-test-2_test.pid").read_text() == "4242\n"
    assert again_pid_file(config) == tmp_path / "logs" / "acme-test-2_test.pid"
    # every file changed copied aside first, as it was
    aside = yaml.safe_load((conf / "servers.yaml.before-environments").read_text())["servers"]
    assert set(aside["acme"]) >= {"production", "test"}
    assert (conf / "schedules.yaml.before-environments").exists()
    # read again as OmniaCLI does; and once split, nothing more to do
    again = cli.load_settings(config)
    assert again.instance("acme", "test").key == "acme-test-2/test"
    assert environments.split(again, apply=True) == []


def again_pid_file(config):
    """Where OmniaCLI looks for the pid of the split test (a process instance's is next to its log)."""
    return cli.load_settings(config).servers["acme-test-2"].test.pid_file


def test_a_backup_folder_already_there_is_left_alone(tmp_path):
    config = machine(tmp_path)
    (tmp_path / "backups" / "acme-test-2" / "test").mkdir(parents=True)
    done = environments.split(cli.load_settings(config), apply=True)
    assert any("exists already" in line for line in done[0].lines)
    assert (tmp_path / "backups" / "acme" / "test" / "one.zip").exists()


def test_the_command(tmp_path, capsys, monkeypatch):
    config = machine(tmp_path)
    assert cli.main(["split-servers", "-c", str(config)]) == 0
    out = capsys.readouterr().out
    assert "acme -> acme + acme-test-2" in out and "Nothing changed" in out
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    assert cli.main(["split-servers", "-c", str(config), "--apply"]) == 2
    monkeypatch.undo()
    assert cli.main(["split-servers", "-c", str(config), "--apply"]) == 0
    assert "Done" in capsys.readouterr().out
    assert cli.main(["split-servers", "-c", str(config)]) == 0
    assert "nothing to split" in capsys.readouterr().out


# --- step 2: the pair of a test or develop server and its production ---------


def split_in_memory(settings):
    """srv of the env fixture as after the split: srv (production) and srv-test (its test)."""
    import dataclasses
    srv = settings.servers["srv"]
    test = srv.instances.pop("test")
    child = dataclasses.replace(srv, name="srv-test", instances={"test": test}, stage="test", parent="srv")
    settings.servers["srv-test"] = child
    return srv, child


async def test_a_test_server_merges_into_the_production_of_its_parent(env):
    from omniacli import ops
    from .test_ops import head, job, push_change, remote_head
    settings = env["settings"]
    srv, child = split_in_memory(settings)
    pair = settings.paired("srv-test")
    assert pair.name == "srv-test" and pair.production is srv.production and pair.test is child.test
    assert settings.paired("srv") is None  # a production alone has nothing to merge
    test = child.test
    push_change(env, "odoo", "test", "feature.txt")
    await ops.pull(job(), test)
    tested = head(test.repository("odoo").path)
    await ops.merge_to_production(job(), pair, settings.backup_dir)
    prod_odoo = srv.production.repository("odoo").path
    assert remote_head(env["remotes"]["odoo"], "main") == head(prod_odoo)
    from .conftest import sh
    sh("git", "merge-base", "--is-ancestor", tested, "HEAD", cwd=prod_odoo)
    # a repository the production has not: said, nothing merged
    extra = dataclasses_replace_repo(test.repositories[0], "extra")
    test.repositories.append(extra)
    import pytest as _pytest
    from omniacli.jobs import JobFailed
    with _pytest.raises(JobFailed, match="has no repository extra: add it to production first"):
        await ops.merge_to_production(job(), pair, settings.backup_dir)


def dataclasses_replace_repo(repo, name):
    import dataclasses
    return dataclasses.replace(repo, name=name)


def test_the_production_of_a_test_server_by_its_name(env):
    settings = env["settings"]
    srv, child = split_in_memory(settings)
    # its dialogs ask /api/servers/<it>/production/...: its parent's
    assert settings.instance("srv-test", "production") is srv.production
    assert settings.instance("srv", "test") is child.test
    settings.servers["srv"].status = "draft"
    assert settings.paired("srv-test") is None and settings.instance("srv-test", "production") is None


async def test_the_pages_say_parent_and_children(client):
    child = await client.get("/servers/acme-test", headers=auth())
    assert child.status_code == 200
    assert "Merge into production acme" in child.text and '/servers/acme"' in child.text
    prod = await client.get("/servers/acme", headers=auth())
    assert "Test and develop servers" in prod.text and '/servers/acme-test"' in prod.text
    assert "Merge" not in prod.text.split("Test and develop servers")[0]
    listed = {s["name"]: s for s in (await client.get("/api/servers", headers=auth())).json()}
    assert (listed["acme-test"]["stage"], listed["acme-test"]["parent"]) == ("test", "acme")
    # merge (07/12/2026): "" as this fork's staging rows say no parent (test_global_lists); None before
    assert listed["acme"]["stage"] == "production" and not listed["acme"]["parent"]
    dash = (await client.get("/", headers=auth())).text
    # the production, then its test server, which says whose it is
    assert dash.index('data-server="acme"') < dash.index('data-server="acme-test"')
    assert 'of <a href="/servers/acme">acme</a>' in dash


async def test_the_merge_of_a_test_server_is_a_job_on_both(client, monkeypatch):
    from omniacli import ops
    seen = {}

    async def fake_merge(job, server, backup_dir):
        seen["pair"] = (server.production.key, server.test.key)

    monkeypatch.setattr(ops, "merge_to_production", fake_merge)
    resp = await client.post("/servers/acme-test/merge", headers=auth())
    assert resp.status_code == 303
    job_id = resp.headers["location"].rsplit("/", 1)[-1]
    for _ in range(200):
        data = (await client.get(f"/api/jobs/{job_id}", headers=auth())).json()
        if data["status"] != "running":
            break
        await asyncio.sleep(0.05)
    assert data["title"] == "Merge acme-test into production acme"
    assert set(data["instances"]) == {"acme/production", "acme-test/test"}
    assert seen["pair"] == ("acme/production", "acme-test/test")
    assert (await client.post("/servers/acme/merge", headers=auth())).status_code == 404


def test_omniacli_says_the_pairs_at_start_and_splits_none(tmp_path, monkeypatch, capsys):
    """Merge of 07/12/2026: the start only says which servers split-servers
    --apply would split; it splits none, as root or as its own user (a split
    renames the test's state kept elsewhere: a decision for Carlo)."""
    config = machine(tmp_path)
    for euid in (0, 1000):
        monkeypatch.setattr(cli.os, "geteuid", lambda: euid)
        cli._split_at_start(cli.load_settings(config))
        assert "split-servers --apply would make its test the server acme-test-2" in capsys.readouterr().err
        assert "acme-test-2" not in yaml.safe_load((config.parent / "servers.yaml").read_text())["servers"]


async def test_the_rest_api_says_stage_and_parent_as_mcp(client):
    """MCP's list_servers and the REST API's instances say the same (merge of 07/12/2026: MCP and REST together)."""
    resp = await client.post("/api/access/tokens/save", headers=auth(),
                             json={"name": "reader", "role": "user", "new": True})
    assert resp.status_code == 200, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['token']}"}
    rows = {(r["server"], r["role"]): r for r in (await client.get("/api/v1/instances", headers=headers)).json()}
    assert (rows[("acme-test", "test")]["stage"], rows[("acme-test", "test")]["parent"]) == ("test", "acme")
    assert (rows[("acme", "production")]["stage"], rows[("acme", "production")]["parent"]) == ("production", None)
