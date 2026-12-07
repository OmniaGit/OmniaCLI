# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A neutralized copy (docs/ux/UX-019): an instance restore_new_instance made
from a backup, neutralized, is no production: its badge and its kind are its
own on the pages, in their model, in the REST API and in MCP; its mark lives
in its instance.json and survives a restart and a restore asked not
neutralized. A token marked «only neutralized copies» is refused, 403 and in
the access log, every neutralize=false; with neutralize=true it goes on."""

import asyncio
import dataclasses
import json
import re
import time
from pathlib import Path

import pytest

pytest.importorskip("mcp")  # the SDK needs Python 3.10

from omniacli import apiguard, plugin_api, stagings, workspaceops, workspacehelper  # noqa: E402
from omniacli.app import create_app  # noqa: E402
from omniacli.config import parse_servers  # noqa: E402
from omniacli.docker import DockerPlugin  # noqa: E402
from omniacli.workspacehelper import INSTANCE_FILE  # noqa: E402

from .conftest import LINK_TOKEN, BasicAsSession  # noqa: E402
from .test_app import AUTH, HOST, POST, client, wait_job  # noqa: E402,F401
from .test_docker import _zip, helper, job  # noqa: E402,F401 - the helper fixture
from .test_identity_import import ADMIN, pair  # noqa: E402,F401 - the pair fixture
from .test_from_link import running  # noqa: E402
from .test_mcp import HEADERS, call  # noqa: E402
from .test_mcp_restore import backup_zip, restoring, through  # noqa: E402,F401 - the restoring fixture
from .test_stacktemplates import root  # noqa: E402,F401 - the root fixture

import httpx  # noqa: E402

COPY = "acme-acme-prod"


@pytest.fixture
def copying(restoring, env, monkeypatch, tmp_path):
    """restoring, its helper's create writing in instance.json what the real one writes of a copy (and of a caught
    mail): the values it was given in made_values."""
    storage = tmp_path / "storage"
    restoring["values"] = {}

    async def create_instance(job, ws, instance, tpl, values, setup=None):
        folder = storage / ws.name / instance
        (folder / "production" / "addons").mkdir(parents=True)
        meta = {"template": tpl.name,
                **({workspacehelper.MAIL_META: True} if values.get(workspacehelper.MAIL_KEY) else {}),
                **({workspacehelper.COPY_META: True} if values.get(workspacehelper.COPY_KEY) else {}),
                **({workspacehelper.RESTORED_META: True}
                   if values.get(workspacehelper.COPY_KEY) and values.get(workspacehelper.RESTORED_KEY) else {})}
        (folder / INSTANCE_FILE).write_text(json.dumps(meta))
        restoring["made"].append(instance)
        restoring["values"][instance] = dict(values)
        return {"type": "docker", "production": {
            "database": instance, "http_port": 20000 + len(restoring["made"]), "repositories": [],
            "restart": {"type": "compose", "service": str(folder / "production"), "sudo": True}}}
    monkeypatch.setattr(workspaceops, "create_instance", create_instance)
    folder = env["settings"].backup_dir / ".imports" / "acme"
    folder.mkdir(parents=True)
    backup_zip(folder / "acme.zip", {"base": "installed"})
    return restoring


async def admin_token(client, name="boss", **marks):
    resp = await client.post("/api/access/tokens/save", headers=POST,
                             json={"name": name, "role": "admin", "new": True, **marks})
    assert resp.status_code == 200, resp.text
    return {**HEADERS, "Authorization": f"Bearer {resp.json()['token']}"}


async def made(client, headers, **arguments):
    answer = await call(client, "restore_new_instance", headers=headers, file="acme.zip", workspace="acme",
                        dry_run=False, allow_missing=True, wait_seconds=30, **arguments)
    assert answer.get("job", {}).get("status") == "success", answer
    return answer


def stagings_file(env):
    settings = env["settings"]
    return (settings.links_file or settings.servers_file).parent / stagings.FILE


def page_link():
    return {"Authorization": f"Bearer {LINK_TOKEN}", "X-OmniaCLI-Prefix": "/links/cliente",
            "X-OmniaCLI-User": "admin", "Accept": "application/json"}


# --- the kind: pages, their model, REST, MCP ------------------------------------------------------------------------

async def test_a_neutralized_restore_is_a_copy_everywhere(copying, client, env):
    boss = await admin_token(client)
    await made(client, boss)
    # the helper is asked to mark it, and to catch its mail as a staging's
    values = copying["values"]["acme-prod"]
    assert values.get(workspacehelper.COPY_KEY) is True and values.get(workspacehelper.MAIL_KEY) is True
    record = stagings.load(stagings_file(env))[COPY]
    assert record["kind"] == stagings.NEUTRALIZED_COPY and not record.get("parent") and record["backup"] == "acme.zip"
    # REST: its kind, and no production's rule
    resp = await client.get("/api/v1/instances", headers={"Authorization": boss["Authorization"]})
    row = next(r for r in resp.json() if r["server"] == COPY)
    assert row["kind"] == "neutralized_copy" and row["by_hand"] is False and row["staging_of"] is None
    srv = next(r for r in resp.json() if r["server"] == "srv" and r["role"] == "production")
    assert srv["kind"] == "production"
    assert next(r for r in resp.json() if r["server"] == "srv" and r["role"] == "test")["kind"] == "test"
    detail = (await client.get(f"/api/v1/instances/{COPY}/production",
                               headers={"Authorization": boss["Authorization"]})).json()
    assert detail["kind"] == "neutralized_copy"
    # MCP: list_servers per instance, read_server for the server
    listed = {s["name"]: s for s in await call(client, "list_servers", headers=boss)}
    assert listed[COPY]["instances"]["production"]["kind"] == "neutralized_copy"
    assert listed["srv"]["instances"]["production"]["kind"] == "production"
    assert (await call(client, "read_server", headers=boss, server_name=COPY))["kinds"] == {
        "production": "neutralized_copy"}
    # the list of the Dashboard and of Instances
    rows = {r["name"]: r for r in (await client.get("/api/servers", headers={"Authorization": AUTH})).json()}
    assert rows[COPY]["kind"] == "neutralized_copy" and rows[COPY]["parent"] == ""
    assert rows["srv"]["kind"] == "production"


async def test_the_page_of_a_copy_says_so(copying, client, env):
    boss = await admin_token(client)
    await made(client, boss)
    html = (await client.get(f"/servers/{COPY}", headers={"Authorization": AUTH})).text
    head = html[html.index("<h1>"):html.index("</h1>")]
    assert "Neutralized copy" in head and "Production" not in head
    assert 'data-env-kind="neutralized_copy"' in html and 'data-env-kind="production"' not in html
    # no New staging of a copy, no Rebuild: it has no production
    assert not re.search(r'<button[^>]*id="staging-new"', html) and "data-rebuild=" not in html
    assert 'id="staging-rebuild"' not in html
    # its model, as a central panel draws it
    data = (await client.get("/api/pages/server", params={"server": COPY}, headers=page_link())).json()
    assert data["context"]["stagings"]["parent"]["kind"] == "neutralized_copy"
    assert [e["kind"] for e in data["context"]["environments"]] == ["neutralized_copy"]
    # a production's page: as it was
    html = (await client.get("/servers/srv", headers={"Authorization": AUTH})).text
    assert "Neutralized copy" not in html[html.index("<h1>"):html.index("</h1>")]


async def test_a_restore_not_neutralized_is_a_production(copying, client, env):
    boss = await admin_token(client)
    await made(client, boss, name="real", neutralize=False)
    values = copying["values"]["real"]
    assert workspacehelper.COPY_KEY not in values and workspacehelper.MAIL_KEY not in values
    assert "acme-real" not in stagings.load(stagings_file(env))
    rows = (await client.get("/api/v1/instances", headers={"Authorization": boss["Authorization"]})).json()
    row = next(r for r in rows if r["server"] == "acme-real")
    assert row["kind"] == "production" and row["by_hand"] is True


# --- the mark survives ----------------------------------------------------------------------------------------------

async def test_the_mark_survives_a_restart_without_its_record(copying, client, env):
    boss = await admin_token(client)
    await made(client, boss)
    # its record lost (a move, a handover, a file restored from before): instance.json still says it
    stagings.save(stagings_file(env), {})
    again = create_app(env["settings"])
    async with running(again):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(again)),
                                     base_url=f"http://{HOST}") as c:
            rows = (await c.get("/api/v1/instances", headers={"Authorization": boss["Authorization"]})).json()
    assert next(r for r in rows if r["server"] == COPY)["kind"] == "neutralized_copy"
    assert stagings.load(stagings_file(env))[COPY]["kind"] == stagings.NEUTRALIZED_COPY


async def test_a_production_restored_neutralized_keeps_its_mark_without_its_record(copying, client, env, monkeypatch):
    """07/12/2026: a production restored neutralized (restore_into_production) became a copy in stagings.json only;
    its instance.json still said a production. Lose stagings.json (a file restored from before, a move, a handover)
    and it was a production again, its next restore not neutralized. Its mark is in its instance.json too now."""
    boss = await admin_token(client)
    await made(client, boss, name="real", neutralize=False)
    folder = env["settings"].servers["acme-real"].production.restart.service
    meta_file = Path(folder).parent / INSTANCE_FILE
    asked = []

    async def helper_(job, *args, **kwargs):
        # the helper's own action, on the instance's folder of the test (no sudo here)
        asked.append(args)
        assert args[0] == "copy-mark" and args[1:] == ("acme", "main", "real"), args
        meta_file.write_text(json.dumps({**json.loads(meta_file.read_text()), workspacehelper.COPY_META: True}))
        return {"workspace": "acme", "instance": "real", workspacehelper.COPY_META: True}
    monkeypatch.setattr(workspaceops, "_helper", helper_)

    async def backup(self, job, instance, dest_dir, options=None):
        # the backup of what the restore replaces, always made first
        dest_dir.mkdir(parents=True, exist_ok=True)
        return backup_zip(dest_dir / "real_20261207_100000.zip", {"base": "installed"})
    monkeypatch.setattr(DockerPlugin, "backup", backup)
    answer = await call(client, "restore_into_production", headers=boss, server_name="acme-real", file="acme.zip",
                        confirm="acme-real", neutralize=True, wait_seconds=30)
    assert answer["status"] == "success", (answer.get("error"), answer.get("lines"))
    assert asked and json.loads(meta_file.read_text()).get(workspacehelper.COPY_META) is True
    assert plugin_api.neutralized_copy(env["settings"].servers["acme-real"].production)
    stagings.save(stagings_file(env), {})
    again = create_app(env["settings"])
    async with running(again):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(again)),
                                     base_url=f"http://{HOST}") as c:
            rows = (await c.get("/api/v1/instances", headers={"Authorization": boss["Authorization"]})).json()
    assert next(r for r in rows if r["server"] == "acme-real")["kind"] == "neutralized_copy"


def test_the_helper_marks_a_production_a_copy(root):  # noqa: F811
    storage = root["storage"]
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "0", "0")
    workspacehelper.create("acme", str(storage), "shop", "odooplm-20", json.dumps({"_roles": ["production"]}))
    meta_file = storage / "acme" / "shop" / INSTANCE_FILE
    before = json.loads(meta_file.read_text())
    action, count = workspacehelper.ACTIONS["copy-mark"]
    assert count == 3 and action("acme", str(storage), "shop")[workspacehelper.COPY_META] is True
    assert json.loads(meta_file.read_text()) == {**before, workspacehelper.COPY_META: True}
    with pytest.raises(workspacehelper.HelperError):
        action("acme", str(storage), "../shop")


def _copy(tmp_path, meta):
    folder = tmp_path / "acme" / "cp"
    (folder / "production").mkdir(parents=True)
    (folder / "instance.json").write_text(json.dumps({"template": "odoo-19", **meta}))
    data = {"type": "docker", "production": {"restart": {"type": "compose", "service": str(folder / "production")},
                                             "repositories": [], "database": "cp"}}
    return parse_servers({"acme-cp": data})["acme-cp"].production


async def test_a_restore_into_a_copy_is_neutralized(helper, tmp_path):  # noqa: F811
    calls, answers = helper
    answers["version"] = (0, "Odoo Server 20.0-20260926")
    inst = _copy(tmp_path, {workspacehelper.COPY_META: True})
    assert plugin_api.COPY_META == workspacehelper.COPY_META
    assert plugin_api.neutralized_copy(inst) and not plugin_api.catches_mail(inst)
    done = job()
    await inst.plugin.restore(done, inst, _zip(tmp_path / "prod.zip"), {"neutralize": False})
    assert ["load", "odoo", "cp", "--neutralize"] in calls
    assert any("is a neutralized copy: the database is neutralized even though it was not asked" in line
               for line in done.lines)


def test_the_helper_marks_a_copy(root):  # noqa: F811
    storage = root["storage"]
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "0", "0")
    workspacehelper.create("acme", str(storage), "cp", "odooplm-20",
                           json.dumps({"_roles": ["production"], workspacehelper.COPY_KEY: True}))
    meta = json.loads((storage / "acme" / "cp" / INSTANCE_FILE).read_text())
    assert meta.get(workspacehelper.COPY_META) is True
    workspacehelper.create("acme", str(storage), "shop", "odooplm-20", json.dumps({"_roles": ["production"]}))
    assert workspacehelper.COPY_META not in json.loads((storage / "acme" / "shop" / INSTANCE_FILE).read_text())


# --- a token of neutralized copies only -----------------------------------------------------------------------------

async def test_a_token_of_neutralized_copies_only(copying, client, env):
    charles = await admin_token(client, "charles", neutralized_only=True)
    settings = env["settings"]
    assert settings.token_neutralized_only("charles") and not settings.token_neutralized_only("boss")
    # the Users page says it, its dialog keeps it
    html = (await client.get("/users", headers={"Authorization": AUTH})).text
    assert 'data-neutralized-only="1"' in html and 'id="id-neutralized-only"' in html
    # neutralize=false: refused, the plan too, with the reason; nothing made
    for dry_run in (True, False):
        refused = await call(client, "restore_new_instance", headers=charles, file="acme.zip", workspace="acme",
                             neutralize=False, dry_run=dry_run, allow_missing=True)
        assert "neutralized_only: The token charles" in refused["error"], refused
        assert "neutralize=true" in refused["error"]
    assert copying["made"] == []
    entries = [e for e in client.app.state.access_log.recent() if "neutralized copies only" in e.get("detail", "")]
    assert entries and entries[-1]["name"] == "charles" and entries[-1].get("status") == 403
    # neutralize=true: as for any token
    answer = await made(client, charles)
    assert answer["new_instance"]["neutralize"] is True
    # REST: the copy off site of a linked machine asked not neutralized, refused before anything is read
    resp = await client.post("/api/v1/links/nope/copies/restore", headers={"Authorization": charles["Authorization"]},
                             json={"destination": "d", "server": "s", "file": "f.zip", "neutralize": False})
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "neutralized_only", resp.text
    assert (await call(client, "restore_offsite_copy", headers=charles, link="nope", destination="d", server="s",
                       file="f.zip", neutralize=False))["error"].count("neutralized_only:") == 1
    # through a link the machine there sees the link, not the token: refused here
    linked = await through(client, charles, "omnia", "restore_new_instance",
                           {"file": "acme.zip", "workspace": "acme", "neutralize": False})
    assert "neutralized_only: The token charles" in linked["error"], linked
    # a token only reads the pages: the New instance dialog of the Backups page is not its way around
    resp = await client.post("/api/workspaces/acme/instances/from-backup",
                             headers={"Authorization": charles["Authorization"]},
                             json={"file": "acme.zip", "neutralize": False})
    assert resp.status_code == 403
    # the mark is saved, and changed by an admin
    resp = await client.post("/api/access/tokens/save", headers=POST,
                             json={"name": "charles", "role": "admin", "neutralized_only": False})
    assert resp.status_code == 200 and not settings.token_neutralized_only("charles")


def test_the_helper_other_tools_call():
    """neutralize_required: the one rule every way that makes or loads an instance from a backup asks."""
    class Settings:
        def token_neutralized_only(self, name):
            return name == "charles"
    from omniacli.auth import Principal
    charles, boss = Principal("charles", "admin", "token"), Principal("boss", "admin", "token")
    person = Principal("charles", "admin", "user")
    assert apiguard.neutralize_required(Settings(), charles)
    assert not apiguard.neutralize_required(Settings(), boss) and not apiguard.neutralize_required(Settings(), person)
    refused = apiguard.neutralize_refusal(Settings(), charles, False, "restore_new_instance")
    assert (refused.status, refused.code) == (403, "neutralized_only") and "neutralize=true" in refused.message
    assert apiguard.neutralize_refusal(Settings(), charles, True, "x") is None
    assert apiguard.neutralize_refusal(Settings(), boss, False, "x") is None


# --- the review of 1510ec0..6cdf343 ---------------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["false", 0, "no", "off", None])
async def test_call_linked_takes_neutralize_true_or_nothing(copying, client, env, value):
    """What the far side's MCP would read as false is refused here: only an absent neutralize or true passes."""
    charles = await admin_token(client, "charles", neutralized_only=True)
    linked = await through(client, charles, "omnia", "restore_new_instance",
                           {"file": "acme.zip", "workspace": "acme", "neutralize": value})
    assert "neutralized_only: The token charles" in linked["error"], linked
    # a call_linked inside a call_linked: refused whatever it carries
    nested = await through(client, charles, "omnia", "call_linked",
                           {"link": "omnia", "tool": "list_servers", "arguments": {}})
    assert "neutralized_only: The token charles" in nested["error"] and "call_linked" in nested["error"], nested
    entries = [e for e in client.app.state.access_log.recent() if "neutralized copies only" in e.get("detail", "")]
    assert len(entries) >= 2 and all(e.get("status") == 403 for e in entries)


async def test_the_far_side_refuses_a_link_that_carries_the_mark(copying, client, env):
    """A link sends x-omniacli-neutralized-only for a token of neutralized copies only: the machine there refuses
    neutralize=false itself, whatever path the near side missed; without the header the same call goes on."""
    settings = env["settings"]
    settings.links["omnia"] = dataclasses.replace(settings.links["omnia"], role="admin")
    link = {**HEADERS, "Authorization": f"Bearer {LINK_TOKEN}", "X-OmniaCLI-User": "mcp-charles"}
    refused = await call(client, "restore_new_instance", headers={**link, apiguard.NEUTRAL_HEADER: "1"},
                         file="acme.zip", workspace="acme", neutralize="false", dry_run=True)
    assert "neutralized_only:" in refused["error"], refused
    plan = await call(client, "restore_new_instance", headers=link, file="acme.zip", workspace="acme",
                      neutralize=False, dry_run=True)
    assert plan.get("dry_run") is True, plan
    assert any("neutralized copies only" in e.get("detail", "") and e["name"].startswith("link omnia")
               for e in client.app.state.access_log.recent())


class Heard:
    """An ASGI app that keeps the headers of each request, then passes it on."""

    def __init__(self, app):
        self.app, self.heard = app, []

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            self.heard.append({k.decode(): v.decode() for k, v in scope.get("headers") or []})
        await self.app(scope, receive, send)


async def test_the_link_carries_the_mark_of_such_a_token_only(env, tmp_path):
    """call_linked of a token of neutralized copies only sends the header; any other token's does not."""
    from omniacli.config import parse_settings
    from .conftest import USER_HASH
    env["settings"].links["omnia"] = dataclasses.replace(env["settings"].links["omnia"], role="admin")
    conf = tmp_path / "here"
    conf.mkdir()
    (conf / "servers.yaml").write_text("servers: {}\n")
    (conf / "links.yaml").write_text(json.dumps({"links": {"cliente": {"url": "http://customer.test",
                                                                       "token": LINK_TOKEN}}}))
    settings = parse_settings({"auth": {"users": {"admin": USER_HASH}}, "backup_dir": str(tmp_path / "hb"),
                               "jobs_dir": str(conf / "jobs"), "servers_file": "servers.yaml"}, base_dir=conf)
    customer = create_app(env["settings"])
    heard = Heard(customer)
    app = create_app(settings, link_transport=httpx.ASGITransport(app=heard))
    async with running(app), running(customer):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(app)),
                                     base_url=f"http://{HOST}") as here:
            charles = await admin_token(here, "charles", neutralized_only=True)
            boss = await admin_token(here, "boss")
            for headers in (charles, boss):
                heard.heard.clear()
                answer = await through(here, headers, "cliente", "list_servers", {})
                assert "error" not in answer if isinstance(answer, dict) else True, answer
                marks = [h.get(apiguard.NEUTRAL_HEADER) for h in heard.heard if h.get("authorization")]
                assert marks and set(marks) == ({"1"} if headers is charles else {None}), marks


async def test_a_token_of_copies_only_receives_nothing_and_brings_nothing_back(client, env):
    charles = await admin_token(client, "charles", neutralized_only=True)
    bearer = {"Authorization": charles["Authorization"]}
    refused = await call(client, "receive_workspace", headers=charles, code="omniacli-consegna-1.x", dry_run=False)
    assert "neutralized_only:" in refused["error"], refused
    resp = await client.post("/api/v1/handovers/receive", headers=bearer,
                             json={"code": "omniacli-consegna-1.x", "dry_run": False})
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "neutralized_only", resp.text
    for step in ("prepare", "complete"):
        refused = await call(client, "move_back", headers=charles, server_name="srv", step=step, confirm="srv")
        assert "neutralized_only:" in refused["error"], refused
    for tail in ("/back", "/back/complete"):
        resp = await client.post(f"/api/v1/moves/srv{tail}", headers=bearer, json={"confirm": "srv"})
        assert resp.status_code == 403 and resp.json()["error"]["code"] == "neutralized_only", (tail, resp.text)
    entries = [e for e in client.app.state.access_log.recent() if "neutralized copies only" in e.get("detail", "")]
    assert len(entries) >= 6 and {e["name"] for e in entries} == {"charles"}
    # a read stays: the dry run of a code receives nothing
    read = await call(client, "receive_workspace", headers=charles, code="omniacli-consegna-1.x")
    assert "neutralized_only" not in json.dumps(read)


async def test_no_staging_of_a_copy(copying, client, env):
    boss = await admin_token(client)
    await made(client, boss)
    refused = await call(client, "create_staging", headers=boss, server_name=COPY)
    assert "neutralized copy" in refused["error"], refused
    resp = await client.post(f"/api/v1/instances/{COPY}/stagings", headers={"Authorization": boss["Authorization"]})
    assert resp.status_code == 409 and "neutralized copy" in resp.json()["error"]["message"], resp.text


async def test_the_records_of_jobs_ending_together_are_all_kept(client, env, monkeypatch):
    """stagings.json changed by many at once (a staging made, a copy recorded, a server removed): under one lock,
    no row is lost, also when the file is slow to write."""
    real_save = stagings.save

    def slow_save(path, data):
        time.sleep(0.02)
        real_save(path, data)
    monkeypatch.setattr(stagings, "save", slow_save)
    change = client.app.state.stagings_change
    await asyncio.gather(*(change(lambda data, n=n: data.update({f"srv-{n}": {"parent": "srv"}})) for n in range(8)))
    assert {f"srv-{n}" for n in range(8)} <= set(stagings.load(stagings_file(env)))


async def test_an_instance_from_an_archive_neutralized_is_a_copy(env, client, monkeypatch, tmp_path):
    from omniacli import ops, stacktemplates
    from omniacli.config import Workspace
    from omniacli.docker import DockerPlugin
    from omniacli.jobs import JobFailed
    from .test_archive_import import TEMPLATE, make_archive
    settings = env["settings"]
    template = stacktemplates.load_template(TEMPLATE)
    monkeypatch.setattr(workspaceops, "templates", lambda: {template.name: template})
    storage = tmp_path / "storage"
    settings.storage_roots = {"main": str(storage)}
    settings.workspaces = {"acme": Workspace("acme", "ACME", servers=[], storage="main",
                                             limits={"disk_gb": 10, "instances": 5})}
    given = {}

    async def create_instance(job, ws, instance, tpl, values, setup=None):
        folder = storage / ws.name / instance
        (folder / "production" / "addons").mkdir(parents=True)
        given[instance] = dict(values)
        (folder / INSTANCE_FILE).write_text(json.dumps(
            {"template": tpl.name, **({"neutralized_copy": True} if values.get(workspacehelper.COPY_KEY) else {})}))
        return {"type": "docker", "production": {"database": instance, "http_port": 20000, "repositories": [],
                                                 "restart": {"type": "compose", "service": str(folder / "production"),
                                                             "sudo": True}}}

    async def nothing(*args, **kwargs):
        return {}

    async def clone(job, ws, instance, role, name, url, branch, git_options=()):
        raise JobFailed("unreachable")
    monkeypatch.setattr(workspaceops, "create_instance", create_instance)
    monkeypatch.setattr(workspaceops, "storage_path", lambda ws: storage)
    for name in ("publish", "_helper", "write_conf"):
        monkeypatch.setattr(workspaceops, name, nothing)
    monkeypatch.setattr(workspaceops, "clone", clone)
    monkeypatch.setattr(DockerPlugin, "restore", nothing)
    monkeypatch.setattr(DockerPlugin, "backup_problem", lambda self, p: None)
    monkeypatch.setattr(DockerPlugin, "pip_requirements", nothing)
    monkeypatch.setattr(ops, "restart", nothing)
    archive = tmp_path / "good.zip"
    make_archive(archive, "c" * 40)
    resp = await client.post("/api/workspaces/acme/archives/upload?name=good.zip",
                             headers={**POST, "Content-Type": "application/zip"}, content=archive.read_bytes())
    assert resp.status_code == 200, resp.text
    resp = await client.post("/api/workspaces/acme/instances/from-archive", headers=POST,
                             json={"instance": "cp", "archive": "upload/archive_good.zip"})
    assert resp.status_code == 200, resp.text
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success", job.get("lines")
    assert given["cp"].get(workspacehelper.COPY_KEY) is True
    assert stagings.load(stagings_file(env))["acme-cp"]["kind"] == stagings.NEUTRALIZED_COPY


async def test_the_identity_import_preview_says_the_mark(pair):
    m = pair.m
    m.web.token_neutralized_only["t-dario"] = True
    m.set_web_access(m.web)
    resp = await pair.get("/api/identities/lab4", headers=ADMIN)
    assert resp.status_code == 200, resp.text
    beta = next(w for w in resp.json()["plan"]["workspaces"] if w["name"] == "beta")
    assert next(r for r in beta["items"] if r["item"] == "tokens")["neutralized"] == ["t-dario"]
    page = (await pair.get("/identities/lab4", headers={"Authorization": ADMIN["Authorization"]})).text
    assert "data-neutralized-only" in page and "t-dario" in page
