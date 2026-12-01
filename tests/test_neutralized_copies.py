# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A neutralized copy (docs/ux/UX-019): an instance restore_new_instance made
from a backup, neutralized, is no production: its badge and its kind are its
own on the pages, in their model, in the REST API and in MCP; its mark lives
in its instance.json and survives a restart and a restore asked not
neutralized. A token marked «only neutralized copies» is refused, 403 and in
the access log, every neutralize=false; with neutralize=true it goes on."""

import json
import re

import pytest

pytest.importorskip("mcp")  # the SDK needs Python 3.10

from omniacli import apiguard, plugin_api, stagings, workspaceops, workspacehelper  # noqa: E402
from omniacli.app import create_app  # noqa: E402
from omniacli.config import parse_servers  # noqa: E402
from omniacli.workspacehelper import INSTANCE_FILE  # noqa: E402

from .conftest import LINK_TOKEN, BasicAsSession  # noqa: E402
from .test_app import AUTH, HOST, POST, client, wait_job  # noqa: E402,F401
from .test_docker import _zip, helper, job  # noqa: E402,F401 - the helper fixture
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
                **({workspacehelper.COPY_META: True} if values.get(workspacehelper.COPY_KEY) else {})}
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
