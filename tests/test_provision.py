# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Odoo servers OmniaCLI makes (odoo/provision.py, odoohelper.py): what
runs without root. The helper's own steps (user, units, sudoers) are tried in
a container (docs/odoo_servers.md)."""

import asyncio
import base64
from pathlib import Path

import httpx
import pytest
import yaml

from omniacli import gitcredentials, odoohelper
from omniacli.app import create_app
from omniacli.config import parse_settings
from omniacli.jobs import JobFailed
from omniacli import odooservers as provision

from .conftest import BasicAsSession, PASSWORD, USER_HASH

HOST = "localhost"


def auth(user="admin"):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{PASSWORD}".encode()).decode(), "Origin": f"http://{HOST}"}


def payload(**changes):
    data = {"name": "acme", "version": "20.0", "test": True,
            "repositories": [{"name": "odoo", "url": "https://github.com/odoo/odoo.git", "production_branch": "20.0"},
                             {"name": "enterprise", "url": "https://github.com/odoo/enterprise.git",
                              "production_branch": "20.0"},
                             {"name": "custom", "url": "https://bitbucket.org/acme/custom.git",
                              "production_branch": "main", "test_branch": "develop"}]}
    data.update(changes)
    return data


# --- the request -------------------------------------------------------------


def test_the_spec_takes_names_branches_and_databases():
    spec = provision.parse_spec(payload(), set())
    assert spec.roles == ["production", "test"]
    assert [r.name for r in spec.repositories] == ["odoo", "enterprise", "custom"]
    assert spec.repositories[2].branches == {"production": "main", "test": "develop"}
    assert spec.repositories[1].branches == {"production": "20.0", "test": "20.0"}
    assert spec.databases == {"production": "acme_prod", "test": "acme_test"}
    only = provision.parse_spec(payload(test=False, databases={"production": "odoo_prod"}), set())
    assert only.roles == ["production"] and only.databases == {"production": "odoo_prod"}


@pytest.mark.parametrize("changes, message", [
    ({"name": "a/b"}, "server name"),
    ({"name": ".."}, "server name"),
    ({"name": "taken"}, "exists already"),
    ({"version": "16.0"}, "one of"),
    ({"repositories": [{"name": "custom", "url": "https://x.org/a.git", "production_branch": "main"}]}, "Odoo's"),
    ({"repositories": [{"name": "odoo", "url": "https://user:tok@github.com/odoo/odoo.git",
                        "production_branch": "20.0"}]}, "https://"),
    ({"repositories": [{"name": "odoo", "url": "git@github.com:odoo/odoo.git", "production_branch": "20.0"}]}, "https://"),
    ({"repositories": [{"name": "odoo", "url": "https://github.com/odoo/odoo.git", "production_branch": "-x"}]}, "branch"),
    ({"databases": {"production": "same", "test": "same"}}, "two databases"),
    ({"databases": {"production": "bad name"}}, "database name"),
])
def test_the_spec_refuses(changes, message):
    with pytest.raises(JobFailed, match=message):
        provision.parse_spec(payload(**changes), {"taken"})


def test_the_python_is_the_newest_that_fits_the_machines_first():
    found = [(Path("/usr/bin/python3.11"), (3, 11)), (Path("/usr/bin/python3.13"), (3, 13)),
             (Path("/opt/omniacli/python/bin/python3.12"), (3, 12)), (Path("/usr/local/bin/python3.15"), (3, 15))]
    assert provision.python_for("20.0", found) == Path("/usr/bin/python3.13")
    assert provision.python_for("18.0", found) == Path("/usr/bin/python3.13")
    assert provision.python_for("20.0", [(Path("/usr/bin/python3.11"), (3, 11)),
                                         (Path("/opt/omniacli/python/bin/python3.12"), (3, 12))]) \
        == Path("/opt/omniacli/python/bin/python3.12")
    assert provision.python_for("20.0", [(Path("/usr/bin/python3.11"), (3, 11))]) is None


def test_free_ports_skip_the_taken_ones():
    pairs = provision.free_ports(2, taken={8069})
    assert pairs[0][0] != 8069 and pairs[0][1] == pairs[0][0] + 3 and len(set(pairs)) == 2


# --- the files ---------------------------------------------------------------


def make_repo(root: Path, name: str, modules: dict[str, list[str]]) -> Path:
    repo = root / name
    for folder, names in modules.items():
        for module in names:
            path = repo / folder / module if folder else repo / module
            path.mkdir(parents=True)
            (path / "__manifest__.py").write_text("{}")
    repo.mkdir(exist_ok=True)
    return repo


def test_the_addons_path_puts_enterprise_first_then_odoo(tmp_path):
    odoo = make_repo(tmp_path, "odoo", {"addons": ["base_setup"]})
    (odoo / "odoo-bin").write_text("")
    enterprise = make_repo(tmp_path, "enterprise", {"": ["web_studio"]})
    plm = make_repo(tmp_path, "odooplm", {"": ["plm"]})
    custom = make_repo(tmp_path, "custom", {"addons": ["a"], "addons_extra/oca": ["b"], "docs": []})
    assert provision.addons_path([odoo, enterprise, plm, custom]) == [
        enterprise, odoo / "addons", plm, custom / "addons", custom / "addons_extra" / "oca"]
    assert provision.addons_path([odoo]) == [odoo / "addons"]
    # no enterprise: Odoo's addons first, the others after it
    assert provision.addons_path([odoo, plm]) == [odoo / "addons", plm]


def test_the_conf_and_its_addons_path_changed_later(tmp_path, monkeypatch):
    monkeypatch.setattr(odoohelper, "BASE", tmp_path)
    text = provision.conf_text("acme", "test", "acme_test", (8079, 8082), [tmp_path / "a", tmp_path / "b"], "secret")
    assert "http_port = 8079\ngevent_port = 8082\n" in text and "workers = 0\n" in text
    assert "dbfilter = ^acme_test$\n" in text and "list_db = False\n" in text and "proxy_mode = True\n" in text
    assert f"data_dir = {tmp_path}/acme/test/data\n" in text and "db_host" not in text
    conf = tmp_path / "odoo.conf"
    provision.write_file(conf, text)
    assert oct(conf.stat().st_mode & 0o777) == "0o640"
    provision.set_addons_path(conf, [tmp_path / "a", tmp_path / "c", tmp_path / "d"])
    after = conf.read_text()
    assert f"addons_path = {tmp_path}/a,\n    {tmp_path}/c,\n    {tmp_path}/d\ndata_dir" in after
    assert "admin_passwd = secret\n" in after and str(tmp_path / "b") not in after


def test_the_servers_file_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(odoohelper, "BASE", tmp_path)
    spec = provision.parse_spec(payload(), set())
    data = provision.server_data(spec)
    # production and test: two servers, the test's parent the production (docs/environments.md)
    assert list(data) == ["acme", "acme-test"]
    prod, test = data["acme"]["production"], data["acme-test"]["test"]
    assert data["acme"]["status"] == "active" and data["acme"]["stage"] == "production"
    assert "parent" not in data["acme"] and "test" not in data["acme"]
    assert data["acme-test"]["stage"] == "test" and data["acme-test"]["parent"] == "acme"
    assert "production" not in data["acme-test"]
    assert prod["run_as"] == "odoo"
    assert prod["restart"] == {"type": "systemd", "service": "odoo-acme-prod", "sudo": True}
    assert prod["odoo_config"] == f"{tmp_path}/acme/prod/odoo.conf"
    assert test["odoo_config"] == f"{tmp_path}/acme/test/odoo.conf"
    assert test["restart"]["service"] == "odoo-acme-test"
    assert [r["branch"] for r in test["repositories"]] == ["20.0", "20.0", "develop"]
    assert list(provision.server_data(provision.parse_spec(payload(test=False), set()))) == ["acme"]


def test_the_wizard_refuses_a_test_name_taken():
    with pytest.raises(JobFailed, match="acme-test exists already"):
        provision.parse_spec(payload(), {"acme-test"})
    provision.parse_spec(payload(test=False), {"acme-test"})


# --- the root helper's checks (as a user: it refuses) ------------------------


def test_the_helper_checks_its_arguments_and_root():
    for argv, message in [([], "usage"), (["prepare", "a"], "takes 3"), (["remove", "a", "test"], "as root")]:
        with pytest.raises(odoohelper.HelperError, match=message):
            odoohelper.run(argv)
    for bad in ("..", "a/b", "a b", "-x", "a" * 65):
        with pytest.raises(odoohelper.HelperError, match="server name"):
            odoohelper.role_folder(bad, "test")
    with pytest.raises(odoohelper.HelperError, match="role"):
        odoohelper.role_folder("acme", "prod")
    with pytest.raises(odoohelper.HelperError, match="python3"):
        odoohelper._python("/tmp/python3; rm")
    with pytest.raises(odoohelper.HelperError, match="is not in"):
        odoohelper._python("/tmp/python3")


def test_the_helper_writes_each_sudoers_line_out():
    text = odoohelper._sudoers_text("omniacli", [["acme", "production"], ["acme", "test"]])
    assert "*" not in text
    assert "omniacli ALL=(odoo) NOPASSWD:SETENV: /opt/omniacli/servers/acme/prod/venv/bin/\n" in text
    assert "--no-ask-password restart odoo-acme-test\n" in text
    unit = odoohelper.unit_text("acme", "production")
    assert "User=odoo\n" in unit and "ExecStart=/opt/omniacli/servers/acme/prod/venv/bin/python " \
        "/opt/omniacli/servers/acme/prod/repos/odoo/odoo-bin -c /opt/omniacli/servers/acme/prod/odoo.conf\n" in unit


# --- the pages ---------------------------------------------------------------


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(odoohelper, "BASE", tmp_path / "servers")
    conf = tmp_path / "conf"
    conf.mkdir()
    settings = parse_settings({
        "auth": {"users": {"admin": USER_HASH, "dev": {"password": USER_HASH, "role": "developer"}}},
        "backup_dir": str(tmp_path / "backups"), "jobs_dir": str(tmp_path / "jobs"),
        "servers_file": "servers.yaml",
    }, base_dir=conf)
    app = create_app(settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(app)), base_url=f"http://{HOST}") as c:
        c.settings = settings
        yield c


async def wait_job(client, job_id):
    for _ in range(400):
        data = (await client.get(f"/api/jobs/{job_id}", headers=auth())).json()
        if data["status"] in ("success", "failed", "interrupted", "stopped"):
            return data
        await asyncio.sleep(0.05)
    raise AssertionError("job did not finish")


async def no_problem():
    return None


async def sudo_refuses():
    return provision.HINT


async def test_the_wizard_page_says_why_it_cannot_create(client, monkeypatch):
    # sudo refused as on a machine without OMNIACLI_ODOO_SERVERS=1: a CI runner's sudo allows everything
    monkeypatch.setattr(provision, "allowed", sudo_refuses)
    page = await client.get("/config/new-odoo", headers=auth())
    assert page.status_code == 200 and "New Odoo server" in page.text
    assert "OMNIACLI_ODOO_SERVERS=1" in page.text  # sudo refuses the helper here
    assert (await client.get("/config/new-odoo", headers=auth("dev"))).status_code == 403
    assert "/config/new-odoo" in (await client.get("/config", headers=auth())).text


async def test_create_saves_the_credentials_and_the_server_live(client, monkeypatch, tmp_path):
    monkeypatch.setattr(provision, "allowed", no_problem)
    monkeypatch.setattr(provision, "python_for", lambda version, found=None: Path("/usr/bin/python3.13"))
    seen = {}

    async def fake_create(job, spec, git_options, save):
        seen["spec"], seen["options"] = spec, git_options
        server = await save(provision.server_data(spec))
        seen["server"] = server

    monkeypatch.setattr(provision, "create", fake_create)
    resp = await client.post("/api/servers/create-odoo", headers=auth(), json=payload(
        credential={"host": "github.com", "username": "omnia", "token": "tok"}))
    assert resp.status_code == 200, resp.text
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success", job
    assert seen["spec"].python == "/usr/bin/python3.13"
    assert "credential.helper=" in seen["options"]
    servers = yaml.safe_load(client.settings.servers_file.read_text())["servers"]
    saved = servers["acme"]
    assert saved["status"] == "active" and saved["production"]["run_as"] == "odoo"
    assert servers["acme-test"]["parent"] == "acme" and servers["acme-test"]["stage"] == "test"
    assert set(seen["server"]) == {"acme", "acme-test"}
    assert [c.name for c in client.settings.children("acme")] == ["acme-test"]
    found = gitcredentials.load(client.settings.credentials_file)
    assert found["server:acme"]["github.com"].token == "tok"
    again = await client.post("/api/servers/create-odoo", headers=auth(), json=payload())
    assert again.status_code == 400 and "exists already" in again.json()["error"]
    assert (await client.post("/api/servers/create-odoo", headers=auth("dev"), json=payload(name="x"))).status_code == 403


async def test_a_failed_creation_takes_its_credentials_away(client, monkeypatch):
    monkeypatch.setattr(provision, "allowed", no_problem)
    monkeypatch.setattr(provision, "python_for", lambda version, found=None: Path("/usr/bin/python3.13"))

    async def failing(job, spec, git_options, save):
        raise JobFailed("clone failed")

    monkeypatch.setattr(provision, "create", failing)
    resp = await client.post("/api/servers/create-odoo", headers=auth(), json=payload(
        credential={"host": "github.com", "username": "omnia", "token": "tok"}))
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "failed"
    assert "server:acme" not in gitcredentials.load(client.settings.credentials_file)
    assert "acme" not in client.settings.servers


async def test_repositories_of_a_server_made_here(client, monkeypatch, tmp_path):
    monkeypatch.setattr(provision, "allowed", no_problem)
    monkeypatch.setattr(provision, "python_for", lambda version, found=None: Path("/usr/bin/python3.13"))

    async def made(job, spec, git_options, save):
        await save(provision.server_data(spec))

    monkeypatch.setattr(provision, "create", made)
    await wait_job(client, (await client.post("/api/servers/create-odoo", headers=auth(), json=payload())).json()["job"])
    page = await client.get("/servers/acme", headers=auth())
    assert page.status_code == 200 and "/api/servers/acme/repositories" in page.text
    calls = []

    async def fake_add(job, server, name, url, branches, git_options, set_repositories):
        calls.append(("add", name, url, branches))

    async def fake_remove(job, server, name, set_repositories):
        calls.append(("remove", name))

    monkeypatch.setattr(provision, "add_repository", fake_add)
    monkeypatch.setattr(provision, "remove_repository", fake_remove)
    add = await client.post("/api/servers/acme/repositories/add", headers=auth(), json={
        "name": "plm", "url": "https://github.com/OmniaGit/odooplm.git", "production_branch": "20.0"})
    await wait_job(client, add.json()["job"])
    # each server its own: the production's repositories here, the test's on its own server
    assert calls[-1] == ("add", "plm", "https://github.com/OmniaGit/odooplm.git", {"production": "20.0"})
    test_page = (await client.get("/servers/acme-test", headers=auth())).text
    assert "/api/servers/acme-test/repositories" in test_page
    # a test server: one branch asked, no production branch; the crumbs say Test, not Both
    assert 'placeholder="branch"' in test_page and "production branch" not in test_page
    assert "Both" not in test_page
    assert 'placeholder="production branch"' in page.text and 'placeholder="test branch"' not in page.text
    test_add = await client.post("/api/servers/acme-test/repositories/add", headers=auth(), json={
        "name": "plm", "url": "https://github.com/OmniaGit/odooplm.git", "test_branch": "dev"})
    await wait_job(client, test_add.json()["job"])
    assert calls[-1] == ("add", "plm", "https://github.com/OmniaGit/odooplm.git", {"test": "dev"})
    taken = await client.post("/api/servers/acme/repositories/add", headers=auth(), json={
        "name": "custom", "url": "https://bitbucket.org/acme/custom.git", "production_branch": "main"})
    assert taken.status_code == 400 and "already" in taken.json()["error"]
    odoo = await client.post("/api/servers/acme/repositories/remove", headers=auth(), json={"name": "odoo"})
    assert odoo.status_code == 400
    gone = await client.post("/api/servers/acme/repositories/remove", headers=auth(), json={"name": "custom"})
    await wait_job(client, gone.json()["job"])
    assert calls[-1] == ("remove", "custom")
    other = await client.post("/api/servers/nope/repositories/add", headers=auth(), json={})
    assert other.status_code == 404


def test_only_omniacli_s_user_through_sudo_or_root_itself(monkeypatch):
    import getpass
    me = getpass.getuser()
    state = {"user": me, "roles": []}
    monkeypatch.setenv("SUDO_USER", "someone-else")
    with pytest.raises(odoohelper.HelperError, match="only"):
        odoohelper._caller(state)
    monkeypatch.setenv("SUDO_USER", me)
    assert odoohelper._caller(state).pw_name == me
    monkeypatch.delenv("SUDO_USER")
    with pytest.raises(odoohelper.HelperError, match="only"):
        odoohelper._caller(state)
    assert odoohelper._caller(state, root_too=True).pw_name == me
    with pytest.raises(odoohelper.HelperError, match="not set up"):
        odoohelper._caller({"user": None, "roles": []}, root_too=True)


# --- New test / New develop (docs/environments.md) -----------------------------


def made_production(tmp_path, monkeypatch, major=19):
    """The production a wizard made, parsed, with odoo/release.py and pyvenv.cfg."""
    from omniacli.config import parse_servers
    monkeypatch.setattr(odoohelper, "BASE", tmp_path)
    spec = provision.parse_spec(payload(test=False), set())
    data = provision.server_data(spec)
    base = tmp_path / "acme" / "prod"
    (base / "repos" / "odoo" / "odoo").mkdir(parents=True)
    (base / "repos" / "odoo" / "odoo" / "release.py").write_text(
        f"RELEASE_LEVELS = []\nversion_info = ({major}, 0, 0, FINAL, 0, '')\n")
    (base / "venv").mkdir(parents=True)
    (base / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\nexecutable = /usr/bin/python3.13\n")
    return parse_servers(data)["acme"]


def test_a_child_request(tmp_path, monkeypatch):
    prod = made_production(tmp_path, monkeypatch)
    spec = provision.parse_child(prod, {"stage": "develop", "name": "acme-dev",
                                        "branches": {"custom": "feature-x"}}, {"acme"}, {"acme_prod"})
    assert (spec.parent, spec.stage, spec.database, spec.copy_data) == ("acme", "develop", "acme_dev", True)
    assert spec.branches == {"odoo": "20.0", "enterprise": "20.0", "custom": "feature-x"}
    assert provision.python_of(prod.production) == "/usr/bin/python3.13"
    assert provision.odoo_major(prod.production) == 19 and provision.can_copy(prod.production) is None
    data = provision.child_data(spec, prod.production)
    assert (data["stage"], data["parent"]) == ("develop", "acme") and "production" not in data
    assert data["test"]["odoo_config"] == f"{tmp_path}/acme-dev/test/odoo.conf"
    assert data["test"]["restart"]["service"] == "odoo-acme-dev-test"
    assert [r["branch"] for r in data["test"]["repositories"]] == ["20.0", "20.0", "feature-x"]
    for bad, message in [({"stage": "staging", "name": "x"}, "stage"),
                         ({"stage": "test", "name": "a b"}, "server name"),
                         ({"stage": "test", "name": "acme"}, "exists already"),
                         ({"stage": "test", "name": "x", "branches": {"odoo": "-x"}}, "branch name"),
                         ({"stage": "test", "name": "x", "database": "acme_prod"}, "another server's")]:
        with pytest.raises(JobFailed, match=message):
            provision.parse_child(prod, bad, {"acme"}, {"acme_prod"})
    assert provision.default_child_name("acme", "test", {"acme", "acme-test"}) == "acme-test-2"
    assert provision.default_child_name("acme", "develop", {"acme"}) == "acme-dev"


def test_odoo_20_children_get_an_empty_database(tmp_path, monkeypatch):
    prod = made_production(tmp_path, monkeypatch, major=20)
    assert "Odoo 20" in provision.can_copy(prod.production)
    with pytest.raises(JobFailed, match="choose an empty database"):
        provision.parse_child(prod, {"stage": "test", "name": "acme-test"}, {"acme"}, set())
    spec = provision.parse_child(prod, {"stage": "test", "name": "acme-test", "data": "empty"}, {"acme"}, set())
    assert spec.copy_data is False


async def test_new_test_and_develop_from_a_production_made_here(client, monkeypatch, tmp_path):
    monkeypatch.setattr(provision, "allowed", no_problem)
    monkeypatch.setattr(provision, "python_for", lambda version, found=None: Path("/usr/bin/python3.13"))

    async def made(job, spec, git_options, save):
        await save(provision.server_data(spec))

    monkeypatch.setattr(provision, "create", made)
    await wait_job(client, (await client.post("/api/servers/create-odoo", headers=auth(),
                                              json=payload(test=False))).json()["job"])
    page = (await client.get("/servers/acme", headers=auth())).text
    assert 'data-new-child="test"' in page and 'data-new-child="develop"' in page and "acme-test" in page
    seen = {}

    async def fake_child(job, spec, production, git_options, backup_dir, parse, save):
        seen["spec"], seen["production"] = spec, production.key
        data = provision.child_data(spec, production)
        assert parse(data).test.options.database == spec.database
        await save({spec.name: data})

    monkeypatch.setattr(provision, "make_child", fake_child)
    monkeypatch.setattr(provision, "python_of", lambda production: "/usr/bin/python3.13")
    resp = await client.post("/api/servers/acme/children/create", headers=auth(), json={
        "stage": "develop", "name": "acme-dev", "data": "empty", "branches": {"custom": "feature-x"}})
    assert resp.status_code == 200, resp.text
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success", job
    assert job["title"] == "New develop server acme-dev of acme"
    assert set(job["instances"]) == {"acme/production", "acme-dev/test"}
    assert seen["production"] == "acme/production" and seen["spec"].python == "/usr/bin/python3.13"
    child = client.settings.servers["acme-dev"]
    assert (child.stage, child.parent, child.active) == ("develop", "acme", True)
    # the child: no New test there, and a production with a child is not deleted
    assert 'data-new-child' not in (await client.get("/servers/acme-dev", headers=auth())).text
    assert (await client.post("/api/servers/acme-dev/children/create", headers=auth(),
                              json={"stage": "test", "name": "x", "data": "empty"})).status_code == 400
    assert (await client.post("/api/servers/acme/children/create", headers=auth("dev"),
                              json={})).status_code == 403
    taken = await client.post("/api/servers/acme/children/create", headers=auth(),
                              json={"stage": "test", "name": "acme-dev", "data": "empty"})
    assert taken.status_code == 400 and "exists already" in taken.json()["error"]


# --- Delete server (docs/environments.md) --------------------------------------


def test_the_helper_role_of_a_server_made_here(tmp_path, monkeypatch):
    from omniacli.config import parse_servers
    monkeypatch.setattr(odoohelper, "BASE", tmp_path)
    pair = parse_servers(provision.server_data(provision.parse_spec(payload(), set())))
    # the wizard's test lives beside its production: the helper knows it as acme test
    assert provision.helper_role(pair["acme-test"].test) == ("acme", "test")
    assert provision.helper_role(pair["acme"].production) == ("acme", "production")
    assert provision.can_delete(pair["acme-test"]) is None
    assert "is a production" in provision.can_delete(pair["acme"])
    prod = made_production(tmp_path / "other", monkeypatch)
    spec = provision.parse_child(prod, {"stage": "develop", "name": "acme-dev", "data": "empty"}, {"acme"}, set())
    child = parse_servers({"acme-dev": provision.child_data(spec, prod.production)})["acme-dev"]
    assert provision.helper_role(child.test) == ("acme-dev", "test")


async def test_delete_a_test_server_made_here(client, monkeypatch):
    monkeypatch.setattr(provision, "allowed", no_problem)
    monkeypatch.setattr(provision, "python_for", lambda version, found=None: Path("/usr/bin/python3.13"))

    async def made(job, spec, git_options, save):
        await save(provision.server_data(spec))

    monkeypatch.setattr(provision, "create", made)
    await wait_job(client, (await client.post("/api/servers/create-odoo", headers=auth(), json=payload())).json()["job"])
    assert "Delete server…" in (await client.get("/servers/acme-test", headers=auth())).text
    assert "Delete server…" not in (await client.get("/servers/acme", headers=auth())).text
    seen = {}

    async def fake_delete(job, server, backup_dir, backup, shared, forget):
        seen.update(server=server.name, backup=backup, shared=shared)
        await forget()

    monkeypatch.setattr(provision, "delete_child", fake_delete)
    refused = await client.post("/api/servers/acme-test/remove", headers=auth(), json={"confirm": "acme"})
    assert refused.status_code == 400 and "type the name" in refused.json()["error"]
    production = await client.post("/api/servers/acme/remove", headers=auth(), json={"confirm": "acme"})
    assert production.status_code == 400 and "is a production" in production.json()["error"]
    assert (await client.post("/api/servers/acme-test/remove", headers=auth("dev"),
                              json={"confirm": "acme-test"})).status_code == 403
    resp = await client.post("/api/servers/acme-test/remove", headers=auth(),
                             json={"confirm": "acme-test", "backup": True})
    assert resp.status_code == 200, resp.text
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success", job
    assert job["title"] == "Delete test server acme-test"
    assert seen == {"server": "acme-test", "backup": True, "shared": False}
    assert "acme-test" not in client.settings.servers and "acme" in client.settings.servers
    # its production can now be deleted: no child left
    assert (await client.post("/api/servers/delete", headers=auth(), json={"name": "acme"})).status_code == 200
