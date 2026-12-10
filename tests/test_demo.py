# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Demo servers (stage demo): their settings, and their database made again
from nothing by the Odoo plugin, by hand (Recreate now) or at the times of
their cron. A fake venv python records what would run."""

import datetime
import types

import pytest
import yaml

from omniacli import config
from omniacli.config import ConfigError, check_parents, parse_servers, server_to_dict
from omniacli.odoo import ops as odoo_ops

from .test_app import HOST, client, wait_job  # noqa: F401
from .test_links import basic

DEMO = {"cron": "0 3 * * 1", "modules": "sale_management, stock,sale_management", "demo_data": True,
        "language": "it_IT"}


def headers(user="admin"):
    return {"Authorization": basic(user), "Origin": f"http://{HOST}"}


def inst(db="demo", venv="/b", repo="/demo/odoo"):
    return {"database": db, "odoo_config": f"/{db}.conf", "log_file": f"/{db}.log", "venv_bin": venv,
            "restart": {"type": "systemd", "service": f"odoo-{db}", "sudo": False},
            "repositories": [{"name": "odoo", "path": repo, "branch": "19.0"}]}


def parsed(data):
    servers = parse_servers(data)
    check_parents(servers)
    return servers


# --- the settings ------------------------------------------------------------


def test_a_demo_server_and_its_settings():
    servers = parsed({"shop": {"stage": "demo", "test": inst(), "demo": DEMO}})
    srv = servers["shop"]
    assert (srv.stage, srv.parent, list(srv.instances)) == ("demo", None, ["test"])
    assert srv.demo.modules == ["sale_management", "stock"]
    assert (srv.demo.cron, srv.demo.demo_data, srv.demo.language) == ("0 3 * * 1", True, "it_IT")
    written = server_to_dict(srv)
    assert written["stage"] == "demo" and written["demo"] == {
        "cron": "0 3 * * 1", "modules": ["sale_management", "stock"], "demo_data": True, "language": "it_IT"}
    # written and read again: the same
    assert parsed({"shop": written})["shop"].demo == srv.demo
    # no language, no demo data: left out, off
    bare = parsed({"shop": {"stage": "demo", "test": inst(), "demo": {"cron": "0 3 * * *", "modules": ["base"]}}})
    assert bare["shop"].demo.demo_data is False and "language" not in server_to_dict(bare["shop"])["demo"]


@pytest.mark.parametrize("server, message", [
    ({"stage": "demo", "test": inst()}, "needs when its database is made again"),
    ({"stage": "demo", "test": inst(), "demo": {**DEMO, "cron": "every monday"}}, "not a crontab expression"),
    ({"stage": "demo", "test": inst(), "demo": {**DEMO, "modules": " , "}}, "at least one module"),
    ({"stage": "demo", "test": inst(), "demo": {**DEMO, "modules": "sale; rm -rf"}}, "is not a module name"),
    ({"stage": "demo", "test": inst(), "demo": {**DEMO, "language": "it_IT;x"}}, "is not a language"),
    ({"stage": "demo", "parent": "acme", "test": inst()}, "a demo server has no parent"),
    ({"stage": "demo", "production": inst()}, "under 'test'"),
    ({"stage": "test", "test": inst(), "demo": DEMO}, "only a demo server has demo settings"),
])
def test_what_a_demo_server_refuses(server, message):
    with pytest.raises(ConfigError, match=message):
        parsed({"acme": {"production": inst(db="p")}, "shop": server})


def test_a_draft_keeps_its_demo_settings_as_written():
    servers = parsed({"shop": {"status": "draft", "stage": "demo", "test": inst(),
                               "demo": {**DEMO, "cron": "nope"}}})
    assert "not a crontab expression" in servers["shop"].error
    assert server_to_dict(servers["shop"])["demo"]["cron"] == "nope"


def test_only_a_type_that_makes_a_database_from_nothing():
    plugin = types.SimpleNamespace(label="Docker Odoo", has_demo_database=False)
    with pytest.raises(ConfigError, match="a Docker Odoo server cannot be a demo server"):
        config.parse_demo("shop", DEMO, plugin)


def test_the_demo_option_of_each_odoo_version():
    # checked 2026-12-09 against Odoo 18, 19 and 20's own parse_config
    assert odoo_ops.demo_option(18, True) == "--without-demo="
    assert odoo_ops.demo_option(18, False) == "--without-demo=all"
    assert odoo_ops.demo_option(19, True) == "--with-demo"
    assert odoo_ops.demo_option(20, False) == "--without-demo"


# --- the database made again ---------------------------------------------------


def demo_server(env, major=19, run_as=None):
    """A live demo server whose venv python records its calls, and whose
    odoo-bin is of Odoo major."""
    tmp = env["tmp"]
    venv = tmp / "demo-venv"
    venv.mkdir(exist_ok=True)
    calls = tmp / "python.log"
    # a script by its file name, odoo-bin's options as given; -c: the database probe of a start
    (venv / "python").write_text(
        f'#!/bin/sh\nargs=""\nfor a; do case "$a" in */*.py) a=$(basename "$a");; */odoo-bin) a=odoo-bin;; esac; '
        f'args="$args $a"; done\n'
        f'case "$1" in -c) echo ok; exit 0;; esac\necho "python$args" >> {calls}\n')
    (venv / "python").chmod(0o755)
    repo = tmp / "demo-odoo"
    (repo / "odoo").mkdir(parents=True, exist_ok=True)
    (repo / "odoo-bin").write_text("")
    (repo / "odoo" / "release.py").write_text(f"version_info = ({major}, 0, 0, 'final', 0, '')\n")
    data = inst(db="DB_demo", venv=str(venv), repo=str(repo))
    data["odoo_config"] = str(tmp / "odoo.conf")
    if run_as:
        data["run_as"] = run_as
    srv = parse_servers({"shop": {"stage": "demo", "test": data, "demo": DEMO}})["shop"]
    env["settings"].servers["shop"] = srv
    return srv, calls


async def test_recreate_now_drops_and_makes_the_database_again(client, env):
    srv, calls = demo_server(env)
    page = (await client.get("/servers/shop", headers=headers("dev"))).text
    assert "Demo database" in page and "/servers/shop/demo/recreate" in page and "sale_management, stock" in page
    # a user sees the settings, not the button
    page = (await client.get("/servers/shop", headers=headers("viewer"))).text
    assert "Demo database" in page and "/servers/shop/demo/recreate" not in page
    assert (await client.post("/servers/shop/demo/recreate", headers=headers("viewer"))).status_code == 403

    resp = await client.post("/servers/shop/demo/recreate", headers=headers("dev"))
    assert resp.status_code == 303, resp.text
    job = await wait_job(client, resp.headers["location"].rsplit("/", 1)[1])
    assert job["status"] == "success", job["lines"]
    assert job["title"] == "Recreate demo database shop/test" and job["source"] == "manual: dev"
    assert any("user admin with password admin" in line for line in job["lines"])
    conf = env["tmp"] / "odoo.conf"
    assert calls.read_text().splitlines() == [
        f"python drop_database.py {conf} DB_demo",
        f"python odoo-bin -c {conf} -d DB_demo -i sale_management,stock --with-demo --stop-after-init "
        "--workers=0 --no-http --logfile= --load-language=it_IT"]
    assert env["calls"].read_text().splitlines() == ["stop odoo-DB_demo", "start odoo-DB_demo"]
    # the page tells the last run
    assert f"/jobs/{job['id']}" in (await client.get("/servers/shop", headers=headers("dev"))).text


async def test_odoo_18_and_without_demo_data(client, env):
    srv, calls = demo_server(env, major=18)
    srv.demo.demo_data = False
    srv.demo.language = ""
    resp = await client.post("/servers/shop/demo/recreate", headers=headers("dev"))
    job = await wait_job(client, resp.headers["location"].rsplit("/", 1)[1])
    assert job["status"] == "success", job["lines"]
    assert calls.read_text().splitlines()[-1].endswith(
        "-i sale_management,stock --without-demo=all --stop-after-init --workers=0 --no-http --logfile=")


async def test_another_odoo_version_is_refused_untouched(client, env):
    srv, calls = demo_server(env, major=17)
    resp = await client.post("/servers/shop/demo/recreate", headers=headers("dev"))
    job = await wait_job(client, resp.headers["location"].rsplit("/", 1)[1])
    assert job["status"] == "failed" and "only on Odoo 18, 19, 20" in job["error"], job
    assert not calls.exists() and not env["calls"].exists()


async def test_an_unknown_module_fails_the_job_and_leaves_it_stopped(client, env):
    srv, calls = demo_server(env)
    python = srv.test.options.venv_bin / "python"
    python.write_text(python.read_text().replace(
        f'echo "python$args" >> {calls}\n',
        f'echo "python$args" >> {calls}\n'
        'case "$args" in *odoo-bin*) echo "WARNING DB_demo odoo.modules.loading: invalid module names, ignored: '
        'stok";; esac\n'))
    resp = await client.post("/servers/shop/demo/recreate", headers=headers("dev"))
    job = await wait_job(client, resp.headers["location"].rsplit("/", 1)[1])
    assert job["status"] == "failed" and "Odoo does not know the modules stok" in job["error"], job
    assert any("is left stopped" in line for line in job["lines"])
    assert env["calls"].read_text().splitlines() == ["stop odoo-DB_demo"]


async def test_the_cron_fires_it_and_skips_while_a_job_runs(client, env):
    srv, calls = demo_server(env)
    scheduler = client.app.state.scheduler
    monday_3 = datetime.datetime(2026, 12, 14, 3, 0)
    assert scheduler.demo_due(monday_3) == [srv]
    assert scheduler.demo_due(monday_3.replace(hour=4)) == []
    # a draft is not live: never fired
    srv.status = "draft"
    assert scheduler.demo_due(monday_3) == []
    srv.status = "active"
    async with client.app.state.jobs.lock(srv.test.key):
        assert scheduler.fire_demo(srv, "cron") is None
    assert scheduler.demo_runs["shop"]["status"] == "skipped"
    job = scheduler.fire_demo(srv, "cron")
    data = await wait_job(client, job.id)
    assert data["status"] == "success" and data["source"] == "demo shop (cron)", data


async def test_the_form_saves_a_demo_server(client, env):
    page = (await client.get("/config/new", headers=headers())).text
    assert 'id="stage-demo"' in page and 'id="demo-cron"' in page and '"has_demo_database": true' in page
    server = {"type": "odoo", "stage": "demo", "test": inst(db="d"),
              "demo": {"cron": "30 2 * * 0", "modules": ["crm"], "demo_data": False, "language": ""}}
    resp = await client.post("/api/servers/save", headers=headers(), json={"original": None, "name": "fair",
                                                                           "server": server})
    assert resp.status_code == 200, resp.text
    saved = env["settings"].servers["fair"]
    assert (saved.stage, saved.demo.cron, saved.demo.modules) == ("demo", "30 2 * * 0", ["crm"])
    on_disk = yaml.safe_load(env["settings"].servers_file.read_text())["servers"]["fair"]
    assert on_disk["demo"] == {"cron": "30 2 * * 0", "modules": ["crm"], "demo_data": False}
    # a demo server with a production: refused
    resp = await client.post("/api/servers/save", headers=headers(), json={
        "original": None, "name": "fair2", "server": {**server, "parent": "srv"}})
    assert resp.status_code == 400 and "no parent" in resp.json()["error"]


async def test_a_live_demo_server_changes_its_settings(client, env):
    srv, calls = demo_server(env)
    # its admins see the form, a developer does not, and may not save
    page = (await client.get("/servers/shop", headers=headers())).text
    assert 'id="demo-edit-modules"' in page and "/api/servers/shop/demo/save" in page
    assert "/api/servers/shop/demo/save" not in (await client.get("/servers/shop", headers=headers("dev"))).text
    new = {"cron": "0 3 * * 0", "modules": ["sale_management", "stock", "mrp"], "demo_data": False, "language": ""}
    resp = await client.post("/api/servers/shop/demo/save", headers=headers("dev"), json={"demo": new})
    assert resp.status_code == 403
    # a setting it refuses: nothing saved
    resp = await client.post("/api/servers/shop/demo/save", headers=headers(), json={"demo": {**new, "modules": []}})
    assert resp.status_code == 400 and "at least one module" in resp.json()["error"]
    assert env["settings"].servers["shop"].demo.modules == ["sale_management", "stock"]
    # saved: live as it was, on disk, and nothing run
    resp = await client.post("/api/servers/shop/demo/save", headers=headers(), json={"demo": new})
    assert resp.status_code == 200 and "job" not in resp.json(), resp.text
    saved = env["settings"].servers["shop"]
    assert saved.active and saved.stage == "demo" and saved.demo.cron == "0 3 * * 0"
    assert saved.demo.modules == ["sale_management", "stock", "mrp"] and not saved.demo.demo_data
    on_disk = yaml.safe_load(env["settings"].servers_file.read_text())["servers"]["shop"]
    assert on_disk["demo"]["modules"] == ["sale_management", "stock", "mrp"]
    assert not calls.exists()
    # and made again now with them
    resp = await client.post("/api/servers/shop/demo/save", headers=headers(), json={"demo": new, "recreate": True})
    assert resp.status_code == 200, resp.text
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success", job["lines"]
    conf = env["tmp"] / "odoo.conf"
    assert calls.read_text().splitlines()[-1] == (
        f"python odoo-bin -c {conf} -d DB_demo -i sale_management,stock,mrp --without-demo --stop-after-init "
        "--workers=0 --no-http --logfile=")


async def test_only_a_demo_server_has_demo_settings_to_change(client, env):
    resp = await client.post("/api/servers/srv/demo/save", headers=headers(), json={"demo": DEMO})
    assert resp.status_code in (404,), resp.text
