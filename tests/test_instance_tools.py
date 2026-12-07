# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The instances an IT agent makes for other agents and deletes when they are done (Carlo, 07/12/2026), by MCP and by
the REST API alike: create_instance (POST /api/v1/workspaces/{workspace}/instances) makes one from a template with
the page's New instance; restore_new_instance (POST /api/v1/workspaces/{workspace}/instances/restore) takes a
template of the dump's series instead of the one of its version; delete_instance (POST
/api/v1/instances/{server}/delete) deletes only a neutralized copy restore_new_instance made new, by the mark of its
instance.json, never a production restored neutralized, with the page's Remove: a dry run first, then confirm = its
name; every call in the access log."""

import json
from pathlib import Path

import pytest

pytest.importorskip("mcp")  # the SDK needs Python 3.10

from omniacli import plugin_api, stacktemplates, stagings, workspacehelper, workspaceops  # noqa: E402
from omniacli.config import Workspace, parse_servers  # noqa: E402
from omniacli.docker import DockerPlugin  # noqa: E402
from omniacli.workspacehelper import COPY_META, INSTANCE_FILE, RESTORED_META  # noqa: E402

from .test_api_v1 import V1, error_of, token  # noqa: E402
from .test_app import POST, client  # noqa: E402,F401
from .test_mcp import HEADERS, call, rpc  # noqa: E402
from .test_mcp_restore import backup_zip, restoring  # noqa: E402,F401 - the restoring fixture
from .test_stacktemplates import root  # noqa: E402,F401 - the root fixture
from .test_neutralized_copies import COPY, admin_token, copying, stagings_file  # noqa: E402,F401

TEMPLATES = Path(__file__).parent.parent / "templates"
TOOLS = {"create_instance", "delete_instance"}


@pytest.fixture
def tools(copying, env, monkeypatch):
    """copying (workspace acme, acme.zip of Odoo 20 in its import area), with the templates odooplm-20, odoo-20 and
    odoo-19, and the root helper's removal faked: what it was asked in removed, the instance's folder gone."""
    found = {t.name: t for t in (stacktemplates.load_template(TEMPLATES / n)
                                 for n in ("odooplm-20", "odoo-20", "odoo-19", "odoo-20-remote"))}
    monkeypatch.setattr(workspaceops, "templates", lambda: found)
    copying["removed"] = []

    async def remove_instance(job, ws, instance, linked=False):
        copying["removed"].append((ws.name, instance))
    monkeypatch.setattr(workspaceops, "remove_instance", remove_instance)
    env["settings"].workspaces["beta"] = Workspace("beta", servers=[], storage="main", limits={"disk_gb": 10})
    return copying


async def scoped(client, workspace="acme", name="acme-sistemista", **marks):
    """A token of the workspace, admin there, made on its page."""
    resp = await client.post(f"/api/workspaces/{workspace}/tokens/save", headers=POST,
                             json={"name": name, "role": "admin", "new": True, **marks})
    assert resp.status_code == 200, resp.text
    return {**HEADERS, "Authorization": f"Bearer {resp.json()['token']}"}


def rest(headers: dict) -> dict:
    return {"Authorization": headers["Authorization"]}


def entries(client) -> list[str]:
    return [e.get("detail", "") for e in client.app.state.access_log.recent()]


async def a_copy(client, headers, **more) -> str:
    """A neutralized copy of acme.zip made by restore_new_instance: its server."""
    answer = await call(client, "restore_new_instance", headers=headers, file="acme.zip", workspace="acme",
                        dry_run=False, allow_missing=True, wait_seconds=30, **more)
    assert answer.get("job", {}).get("status") == "success", answer
    return answer["server"]


# --- create_instance ------------------------------------------------------------------------------------------------

async def test_create_instance_dry_run_then_the_job(tools, client, env):
    settings = env["settings"]
    boss = await admin_token(client)
    names = {t["name"] for t in (await rpc(client, "tools/list", headers=boss)).json()["result"]["tools"]}
    assert TOOLS <= names
    plan = await call(client, "create_instance", headers=boss, workspace="acme", instance="qa1", template="odoo-20")
    # the default is a dry run: every check, nothing made, nothing reserved in the workspace
    assert plan["dry_run"] is True and plan["server"] == "acme-qa1" and plan["template"] == "odoo-20", plan
    assert tools["made"] == [] and "acme-qa1" not in settings.workspaces["acme"].servers
    made = await call(client, "create_instance", headers=boss, workspace="acme", instance="qa1", template="odoo-20",
                      dry_run=False, wait_seconds=30)
    assert made["job"]["status"] == "success" and made["server"] == "acme-qa1", made
    assert tools["made"] == ["qa1"] and "acme-qa1" in settings.servers
    assert "acme-qa1" in settings.workspaces["acme"].servers
    # the page's refusals, unchanged: the name taken, an unknown template, a bad name, a field of no template
    for args, said in (({"instance": "qa1", "template": "odoo-20"}, "exists already"),
                       ({"instance": "qa2", "template": "nope"}, "No template"),
                       ({"instance": "Bad", "template": "odoo-20"}, "lower case"),
                       ({"instance": "qa2", "template": "odoo-20", "values": {"IMAGE": "evil"}}, "not one of")):
        for dry_run in (True, False):
            refused = await call(client, "create_instance", headers=boss, workspace="acme", dry_run=dry_run, **args)
            assert said in refused.get("error", ""), (args, dry_run, refused)
    assert tools["made"] == ["qa1"]
    assert any(d.startswith("create_instance acme/qa1: job ") for d in entries(client)), entries(client)
    assert any(d.startswith("create_instance acme/qa1 (dry run): checked") for d in entries(client))


async def test_create_instance_over_rest(tools, client, env):
    boss = rest(await admin_token(client))
    url = f"{V1}/workspaces/acme/instances"
    resp = await client.post(url, headers=boss, json={"instance": "qa1", "template": "odoo-20"})
    assert resp.status_code == 200 and resp.json()["dry_run"] is True and resp.json()["job"] is None, resp.text
    assert tools["made"] == []
    key = {**boss, "Idempotency-Key": "qa1-once"}
    first = await client.post(url, headers=key, json={"instance": "qa1", "template": "odoo-20", "dry_run": False})
    assert first.status_code == 200 and first.json()["server"] == "acme-qa1", first.text
    again = await client.post(url, headers=key, json={"instance": "qa1", "template": "odoo-20", "dry_run": False})
    assert again.headers.get("Idempotent-Replayed") == "true" and again.json()["job"]["id"] == first.json()["job"]["id"]
    assert (await client.get(first.json()["follow"], headers=boss)).status_code == 200
    error_of(await client.post(url, headers=boss, json={"instance": "qa1", "template": "odoo-20", "dry_run": False}),
             400, "refused")


async def test_create_instance_who_may(tools, client, env):
    developer = {**HEADERS, **await token(client, "dev-bot", "developer")}
    neutral = await admin_token(client, "copies-bot", neutralized_only=True)
    limited = await admin_token(client, "lim-bot", servers=["srv"])
    beta = await scoped(client, "beta", "beta-bot")
    acme = await scoped(client)
    body = {"instance": "qa9", "template": "odoo-20", "dry_run": False}
    for headers, said, status, code in ((developer, "role admin", 403, "forbidden"),
                                        (neutral, "neutralized copies only", 403, "neutralized_only"),
                                        (limited, "some servers", 403, "forbidden"),
                                        (beta, "workspace beta", 403, "forbidden")):
        refused = await call(client, "create_instance", headers=headers, workspace="acme", **body)
        assert said in refused.get("error", ""), (headers, refused)
        resp = await client.post(f"{V1}/workspaces/acme/instances", headers=rest(headers), json=body)
        assert resp.status_code == status and resp.json()["error"]["code"] in (code, "forbidden"), resp.text
    assert tools["made"] == []
    # the workspace's own token makes one there, its name forced to its workspace
    made = await call(client, "create_instance", headers=acme, workspace="acme", wait_seconds=30, **body)
    assert made["job"]["status"] == "success", made
    assert any("refused: create_instance acme/qa9 (neutralized_only)" in d for d in entries(client))


# --- restore_new_instance with template ------------------------------------------------------------------------------

async def test_restore_takes_a_template_of_the_dumps_series(tools, client, env):
    boss = await admin_token(client)
    # without template: the one of its version (odoo-20 first for 20.0)
    plan = await call(client, "restore_new_instance", headers=boss, file="acme.zip", workspace="acme")
    assert plan["new_instance"]["template"] == "odoo-20" and "template odoo-20" in plan["message"], plan
    plan = await call(client, "restore_new_instance", headers=boss, file="acme.zip", workspace="acme",
                      template="odooplm-20")
    assert plan["new_instance"]["template"] == "odooplm-20" and "odooplm-20 (asked)" in plan["message"], plan
    for args, said in (({"template": "odoo-19"}, "a database is not loaded into another version"),
                       ({"template": "nope"}, "No template 'nope'")):
        for dry_run in (True, False):
            refused = await call(client, "restore_new_instance", headers=boss, file="acme.zip", workspace="acme",
                                 dry_run=dry_run, allow_missing=True, **args)
            assert said in refused.get("error", ""), (args, refused)
    assert tools["made"] == []
    server = await a_copy(client, boss, template="odooplm-20")
    meta = json.loads((Path(tools_storage(env)) / "acme" / server[len("acme-"):] / INSTANCE_FILE).read_text())
    assert meta["template"] == "odooplm-20" and meta[COPY_META] is True
    # over REST: the same plan, the same refusal
    url = f"{V1}/workspaces/acme/instances/restore"
    resp = await client.post(url, headers=rest(boss), json={"file": "acme.zip", "template": "odooplm-20"})
    assert resp.status_code == 200 and resp.json()["new_instance"]["template"] == "odooplm-20", resp.text
    said = error_of(await client.post(url, headers=rest(boss), json={"file": "acme.zip", "template": "odoo-19"}),
                    400, "refused")
    assert "Odoo 19" in said and "Odoo 20" in said


def tools_storage(env) -> str:
    return env["settings"].storage_roots["main"]


async def test_restore_over_rest_who_may(tools, client, env):
    url = f"{V1}/workspaces/acme/instances/restore"
    neutral = rest(await admin_token(client, "copies-bot", neutralized_only=True))
    error_of(await client.post(url, headers=neutral, json={"file": "acme.zip", "neutralize": False}), 403,
             "neutralized_only")
    beta = rest(await scoped(client, "beta", "beta-bot"))
    assert (await client.post(url, headers=beta, json={"file": "acme.zip"})).status_code == 403
    resp = await client.post(url, headers=neutral, json={"file": "acme.zip", "dry_run": False, "allow_missing": True})
    assert resp.status_code == 200 and resp.json()["job"]["id"], resp.text


# --- delete_instance ------------------------------------------------------------------------------------------------

async def test_create_restore_with_template_delete(tools, client, env):
    """The whole path of the IT agent: an instance from a template, a copy with a template of its choice, the copy
    deleted (a dry run first, then confirm); the instance from the template, unmarked, is never deleted here."""
    settings = env["settings"]
    boss = await admin_token(client)
    made = await call(client, "create_instance", headers=boss, workspace="acme", instance="qa1", template="odoo-20",
                      dry_run=False, wait_seconds=30)
    assert made["job"]["status"] == "success", made
    copy = await a_copy(client, boss, template="odooplm-20")
    assert copy == COPY
    backup = settings.backup_dir / copy / "production" / "before.zip"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b"zip")
    # an instance made from a template is no copy: refused, dry run or not, whatever the confirm
    for dry_run in (True, False):
        refused = await call(client, "delete_instance", headers=boss, server_name="acme-qa1", dry_run=dry_run,
                             confirm="acme-qa1")
        assert "not_a_neutralized_copy" in refused.get("error", ""), refused
    plan = await call(client, "delete_instance", headers=boss, server_name=copy)
    assert plan["dry_run"] is True and plan["kind"] == "neutralized_copy", plan
    removes = plan["removes"]
    assert removes["compose_projects"] == [f"{copy}-production"]
    assert f"{copy}-production-odoo-1" in removes["containers"] and f"{copy}-production-db-1" in removes["containers"]
    assert removes["databases"][0]["database"] == "acme-prod" and removes["folder"].endswith("/acme/acme-prod")
    assert plan["keeps"]["backups"] == {"production": 1} and "kept" in plan["keeps"]["note"]
    assert tools["removed"] == [] and copy in settings.servers
    for confirm in ("", "acme-qa1"):
        refused = await call(client, "delete_instance", headers=boss, server_name=copy, dry_run=False, confirm=confirm)
        assert "confirm_required" in refused.get("error", ""), refused
    done = await call(client, "delete_instance", headers=boss, server_name=copy, dry_run=False, confirm=copy,
                      wait_seconds=30)
    assert done["job"]["status"] == "success" and done["keeps"]["backups"] == {"production": 1}, done
    # what the page's Remove removes: the helper's removal, the server, the workspace's name, the copy's record
    assert tools["removed"] == [("acme", "acme-prod")] and copy not in settings.servers
    assert copy not in settings.workspaces["acme"].servers and copy not in stagings.load(stagings_file(env))
    # and what it keeps: the backups
    assert backup.is_file()
    assert "acme-qa1" in settings.servers
    found = entries(client)
    assert any(d.startswith(f"delete_instance {copy} (dry run): checked") for d in found), found
    assert any(d.startswith(f"delete_instance {copy}: job ") for d in found), found
    assert any(d.startswith("refused: delete_instance acme-qa1") and "not_a_neutralized_copy" in d for d in found)


async def test_the_mark_is_read_from_instance_json_only(tools, client, env):
    """stagings.json saying a copy is not enough: the mark is the instance.json's; a test server is refused too."""
    settings = env["settings"]
    boss = await admin_token(client)
    await call(client, "create_instance", headers=boss, workspace="acme", instance="qa1", template="odoo-20",
               dry_run=False, wait_seconds=30)
    data = stagings.load(stagings_file(env))
    data["acme-qa1"] = {"kind": stagings.NEUTRALIZED_COPY, "backup": "x.zip", "created": "2026-12-07T10:00:00"}
    stagings.save(stagings_file(env), data)
    refused = await call(client, "delete_instance", headers=boss, server_name="acme-qa1")
    assert "not_a_neutralized_copy" in refused.get("error", ""), refused
    # a test server of the workspace (no production of its own)
    folder = Path(tools_storage(env)) / "acme" / "tst"
    (folder / "test").mkdir(parents=True)
    settings.servers = {**settings.servers, **parse_servers({"acme-tst": {
        "type": "docker", "status": "active", "stage": "test", "parent": "acme-qa1", "test": {
            "database": "tst", "http_port": 20099, "repositories": [],
            "restart": {"type": "compose", "service": str(folder / "test"), "sudo": True}}}}, settings.logs_dir)}
    settings.workspaces["acme"].servers.append("acme-tst")
    error_of(await client.post(f"{V1}/instances/acme-tst/delete", headers=rest(boss),
                               json={"dry_run": False, "confirm": "acme-tst"}), 403, "not_a_neutralized_copy")
    assert tools["removed"] == []
    # a production of no workspace (srv): nothing to delete here
    error_of(await client.post(f"{V1}/instances/srv/delete", headers=rest(boss), json={}), 404, "not_found")


async def test_delete_who_may(tools, client, env):
    boss = await admin_token(client)
    copy = await a_copy(client, boss)
    beta = await scoped(client, "beta", "beta-bot")
    acme = await scoped(client)
    neutral = await admin_token(client, "copies-bot", neutralized_only=True)
    developer = {**HEADERS, **await token(client, "dev-bot", "developer")}
    # a developer's token: the tool is not its own
    assert "role admin" in (await call(client, "delete_instance", headers=developer, server_name=copy))["error"]
    assert (await client.post(f"{V1}/instances/{copy}/delete", headers=rest(developer), json={})).status_code == 403
    # another workspace's token does not reach it, by MCP nor REST
    assert "No active server" in (await call(client, "delete_instance", headers=beta, server_name=copy))["error"]
    assert (await client.post(f"{V1}/instances/{copy}/delete", headers=rest(beta), json={})).status_code == 403
    # nor does a token of the machine limited to other servers, nor a CI's
    limited = await admin_token(client, "lim-bot", servers=["srv"])
    assert "No active server" in (await call(client, "delete_instance", headers=limited, server_name=copy))["error"]
    ci = await admin_token(client, "ci-bot", ci=True)
    assert "CI token" in (await call(client, "delete_instance", headers=ci, server_name=copy))["error"]
    error_of(await client.post(f"{V1}/instances/{copy}/delete", headers=rest(ci), json={}), 403, "forbidden")
    # REST: a wrong confirm, then the workspace's token of neutralized copies only deletes it
    error_of(await client.post(f"{V1}/instances/{copy}/delete", headers=rest(acme),
                               json={"dry_run": False, "confirm": "nope"}), 400, "confirm_required")
    plan = await client.post(f"{V1}/instances/{copy}/delete", headers=rest(neutral), json={})
    assert plan.status_code == 200 and plan.json()["dry_run"] is True and plan.json()["job"] is None, plan.text
    # a workspace's token never reads the folders of this machine
    plan = (await client.post(f"{V1}/instances/{copy}/delete", headers=rest(acme), json={})).json()
    assert not plan["removes"]["folder"].startswith("/"), plan
    resp = await client.post(f"{V1}/instances/{copy}/delete", headers=rest(neutral),
                             json={"dry_run": False, "confirm": copy})
    assert resp.status_code == 200 and resp.json()["job"]["id"], resp.text
    assert resp.json()["follow"].endswith(resp.json()["job"]["id"])


def test_their_texts_in_italian():
    from omniacli import i18n

    said = ("acme-qa1 is not a neutralized copy (its instance.json has no mark of one; it is a production): "
            "delete_instance deletes neutralized copies only. A production, a test or a staging is deleted by a "
            "person from its workspace's page")
    assert i18n.tr("it", said).startswith("acme-qa1 non è una copia neutralizzata (")
    said = ("acme.zip is a database of Odoo 20, the template odoo-19 is of Odoo 19: a database is not loaded into "
            "another version")
    assert i18n.tr("it", said) == ("acme.zip è un database di Odoo 20, il modello odoo-19 è di Odoo 19: un database "
                                   "non si carica in un'altra versione")
    assert i18n.tr("it", "It has no backup on this machine") == "Non ha backup su questa macchina"


async def test_review_of_07_12(tools, client, env):
    """A CI token makes no instance; a remote template and template with staging_of are refused; a marked copy that
    a staging follows is not deleted; an MCP call repeated with its idempotency_key answers the same shape."""
    boss = await admin_token(client)
    ci = await admin_token(client, "ci-bot", ci=True)
    assert "CI token" in (await call(client, "create_instance", headers=ci, workspace="acme", instance="qa1",
                                     template="odoo-20"))["error"]
    error_of(await client.post(f"{V1}/workspaces/acme/instances", headers=rest(ci),
                               json={"instance": "qa1", "template": "odoo-20"}), 403, "forbidden")
    assert any("refused: create_instance acme/qa1 (dry run) (forbidden)" in d for d in entries(client))
    first = await call(client, "create_instance", headers=boss, workspace="acme", instance="qa1", template="odoo-20",
                       dry_run=False, wait_seconds=30, idempotency_key="qa1-mcp")
    again = await call(client, "create_instance", headers=boss, workspace="acme", instance="qa1", template="odoo-20",
                       dry_run=False, wait_seconds=30, idempotency_key="qa1-mcp")
    assert again["server"] == first["server"] == "acme-qa1" and again["job"]["id"] == first["job"]["id"], again
    assert tools["made"] == ["qa1"]
    for args, said in (({"template": "odoo-20-remote"}, "on another machine"),
                       ({"template": "odooplm-20", "staging_of": "acme-qa1"}, "template: a staging")):
        refused = await call(client, "restore_new_instance", headers=boss, file="acme.zip", workspace="acme", **args)
        assert said in refused.get("error", ""), (args, refused)
    copy = await a_copy(client, boss)
    data = stagings.load(stagings_file(env))
    data["acme-stg"] = {"parent": copy, "created": "2026-12-07T10:00:00"}
    stagings.save(stagings_file(env), data)
    refused = await call(client, "delete_instance", headers=boss, server_name=copy)
    assert "not_a_neutralized_copy" in refused["error"] and "acme-stg" in refused["error"], refused
    assert tools["removed"] == []
    # a developer's refusal by MCP is in the access log too
    developer = {**HEADERS, **await token(client, "dev-bot", "developer")}
    await call(client, "delete_instance", headers=developer, server_name=copy)
    assert any(d.startswith("refused: delete_instance: delete_instance needs") for d in entries(client))


async def test_a_production_restored_neutralized_is_never_deleted(tools, client, env, monkeypatch):
    """Carlo, 07/12/2026: «eliminare un'istanza neutralizzata, mai una produzione». A production restored neutralized
    (restore_into_production, its instance.json marked by copy-mark) is still the customer's production: refused,
    even with nothing following it; a copy restore_new_instance made new is deleted."""
    settings = env["settings"]
    boss = await admin_token(client)
    await call(client, "create_instance", headers=boss, workspace="acme", instance="real", template="odoo-20",
               dry_run=False, wait_seconds=30)
    meta_file = Path(settings.servers["acme-real"].production.restart.service).parent / INSTANCE_FILE

    async def helper_(job, *args, **kwargs):
        # the helper's own action (workspacehelper.copy_mark) on the test's folder: COPY_META, nothing else
        assert args[0] == "copy-mark", args
        meta_file.write_text(json.dumps({**json.loads(meta_file.read_text()), COPY_META: True}))
        return {COPY_META: True}
    monkeypatch.setattr(workspaceops, "_helper", helper_)

    async def backup(self, job, instance, dest_dir, options=None):
        dest_dir.mkdir(parents=True, exist_ok=True)
        return backup_zip(dest_dir / "real_20261207_100000.zip", {"base": "installed"})
    monkeypatch.setattr(DockerPlugin, "backup", backup)
    answer = await call(client, "restore_into_production", headers=boss, server_name="acme-real", file="acme.zip",
                        confirm="acme-real", neutralize=True, wait_seconds=30)
    assert answer["status"] == "success", (answer.get("error"), answer.get("lines"))
    production = settings.servers["acme-real"].production
    assert plugin_api.neutralized_copy(production) and not plugin_api.restored_copy(production)
    assert not settings.children("acme-real")
    assert not any(i.get("parent") == "acme-real" for i in stagings.load(stagings_file(env)).values())
    neutral = await admin_token(client, "copies-bot", neutralized_only=True)
    for headers in (boss, neutral):
        for dry_run in (True, False):
            refused = await call(client, "delete_instance", headers=headers, server_name="acme-real",
                                 dry_run=dry_run, confirm="acme-real")
            assert "not_a_neutralized_copy" in refused.get("error", ""), refused
            assert "still the customer's production" in refused["error"] and "Remove" in refused["error"], refused
    error_of(await client.post(f"{V1}/instances/acme-real/delete", headers=rest(boss),
                               json={"dry_run": False, "confirm": "acme-real"}), 403, "not_a_neutralized_copy")
    assert tools["removed"] == [] and "acme-real" in settings.servers
    # the copy restore_new_instance makes carries the mark of its own, and is deleted
    copy = await a_copy(client, boss)
    assert json.loads((Path(settings.servers[copy].production.restart.service).parent
                       / INSTANCE_FILE).read_text())[RESTORED_META] is True
    done = await call(client, "delete_instance", headers=neutral, server_name=copy, dry_run=False, confirm=copy,
                      wait_seconds=30)
    assert done["job"]["status"] == "success", done
    assert tools["removed"] == [("acme", "acme-prod")] and "acme-real" in settings.servers


async def test_a_copy_made_before_the_mark_is_refused(tools, client, env):
    """A copy marked before this release (COPY_META alone) cannot be told from a production restored neutralized:
    refused, the page's Remove named as the way to delete it."""
    settings = env["settings"]
    boss = await admin_token(client)
    copy = await a_copy(client, boss)
    meta_file = Path(settings.servers[copy].production.restart.service).parent / INSTANCE_FILE
    meta = json.loads(meta_file.read_text())
    del meta[RESTORED_META]
    meta_file.write_text(json.dumps(meta))
    refused = await call(client, "delete_instance", headers=boss, server_name=copy)
    assert "made before this release" in refused.get("error", "") and "Remove" in refused["error"], refused
    assert tools["removed"] == []


def test_the_helper_writes_the_mark_of_a_restored_copy_only_with_a_copy(root):  # noqa: F811
    storage = root["storage"]
    workspacehelper.disk("acme", str(storage), "2")
    workspacehelper.limits("acme", "0", "0")
    for instance, given in (("cp", {workspacehelper.COPY_KEY: True, workspacehelper.RESTORED_KEY: True}),
                            ("lone", {workspacehelper.RESTORED_KEY: True}), ("old", {workspacehelper.COPY_KEY: True})):
        workspacehelper.create("acme", str(storage), instance, "odooplm-20",
                               json.dumps({"_roles": ["production"], **given}))
    meta = {i: json.loads((storage / "acme" / i / INSTANCE_FILE).read_text()) for i in ("cp", "lone", "old")}
    assert meta["cp"][COPY_META] is True and meta["cp"][RESTORED_META] is True
    assert COPY_META not in meta["lone"] and RESTORED_META not in meta["lone"]
    assert meta["old"][COPY_META] is True and RESTORED_META not in meta["old"]
