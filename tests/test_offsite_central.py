# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 4, «Il centrale conosce le destinazioni» (§16.4): the machine's snapshot answers the central panel's
admin link only, every read in its access log with who asked; /api/info says offsite_revision to a link, a hash that
moves with a destination, a secret or a key and says none; the switch per link, off by default, on and off with the
link's name typed (page, REST and MCP), keeps machine-destinations/<link>.json (600, folder 700) and deletes it; a write
through the link reads the copy again at once, a change made on the machine is read at the next look; a key that
changes is kept 13 months, a workspace's destination taken away is deleted at once; the proxy refuses api/offsite/
with 404; the central panel's encrypted backup carries the copy and a restore brings it back; no secret by value in
a page, an answer or a log."""

import datetime
import json
import stat

import httpx
import pytest
import yaml

from omniacli import apiv1, centralbackup, destinations, offsitecentral, pullcrypto
from omniacli.app import create_app
from omniacli.auth import Principal
from omniacli.config import LinkAccess, Workspace, parse_settings

from .conftest import TOKEN, USER_HASH, BasicAsSession, hash_token
from .test_delegated_scope import running
from .test_identity_import import Machine
from .test_mcp import HEADERS as MCP_HEADERS, call, rpc

CENTRAL_LINK_TOKEN = "central-admin-link-token-for-destinations"
DEV_LINK_TOKEN = "central-developer-link-token-for-destinations"
HOST = "central.test"
ADMIN = {"Authorization": "Basic YWRtaW46c2VjcmV0", "Accept": "application/json"}
POST = {**ADMIN, "Origin": f"http://{HOST}"}
SFTP_A_PASS = "Sftp-A-Secret-pw-0193"
SFTP_WS_PASS = "Sftp-WS-Secret-pw-7731"
NEW_PASS = "Sftp-New-Secret-pw-5520"


def _dest(name, password, workspace="", key=None):
    return destinations.parse_destination(name, {
        "kind": "sftp", "path": f"vault/{name}", "workspace": workspace,
        "settings": {"host": "172.30.0.9", "user": "omnia", "pass": password}, "key": key or pullcrypto.new_key()})


def _seed(settings) -> dict:
    found = {"sftp-a": _dest("sftp-a", SFTP_A_PASS), "sftp-ws": _dest("sftp-ws", SFTP_WS_PASS, "acme")}
    destinations.save_destinations(settings.destinations_file, found)
    choices = destinations.load_choices(settings.destinations_file)
    choices.default = "sftp-a"
    choices.instances["srv/production"] = {"destination": "sftp-ws", "since": "2026-11-30T09:00:00"}
    destinations.save_choices(settings.destinations_file, choices)
    return found


@pytest.fixture
async def pair(env, tmp_path):
    """lab4 (the machine: srv of the workspace acme, sftp-a its default, sftp-ws of acme chosen by srv/production) and
    lab3 (the central), linked with the admin role (lab4) and the developer role (lab4dev)."""
    m = env["settings"]
    m.workspaces["acme"] = Workspace("acme", servers=["srv"])
    m.fixed.links["central"] = LinkAccess(hash_token(CENTRAL_LINK_TOKEN), "admin")
    m.fixed.links["central-dev"] = LinkAccess(hash_token(DEV_LINK_TOKEN), "developer")
    m.set_web_access(m.web)
    found = _seed(m)
    machine_app = create_app(m)
    machine = Machine(machine_app)
    conf = tmp_path / "central"
    conf.mkdir()
    (conf / "links.yaml").write_text(yaml.safe_dump({"links": {
        "lab4": {"url": "http://machine.test", "token": CENTRAL_LINK_TOKEN},
        "lab4dev": {"url": "http://machine.test", "token": DEV_LINK_TOKEN}}}))
    central = parse_settings({"auth": {"users": {"admin": USER_HASH, "dev": {"password": USER_HASH,
                                                                            "role": "developer"}},
                                       "tokens": {"tester": hash_token(TOKEN)}},
                              "backup_dir": str(tmp_path / "cb"), "jobs_dir": str(conf / "jobs"),
                              "servers_file": "servers.yaml"}, base_dir=conf)
    app = create_app(central, link_transport=machine)
    async with running(machine_app, app), httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(app)),
                                                            base_url=f"http://{HOST}") as c:
        c.app, c.machine, c.machine_app, c.m, c.central = app, machine, machine_app, m, central
        c.secrets = [SFTP_A_PASS, SFTP_WS_PASS, NEW_PASS, found["sftp-a"].key, found["sftp-ws"].key]
        c.file = central.jobs_dir.parent / offsitecentral.FOLDER / "lab4.json"
        yield c


def link_headers(token, user="admin", role="admin"):
    return {"Authorization": f"Bearer {token}", "X-OmniaCLI-User": user, "X-OmniaCLI-Role-Cap": role,
            "X-OmniaCLI-Prefix": "/links/lab4", "Accept": "application/json"}


async def machine_get(pair, path, headers):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pair.machine_app), base_url="http://m") as m:
        return await m.get(path, headers=headers)


def snapshots(pair) -> int:
    return sum(1 for p, _ in pair.machine.asked if p == offsitecentral.API + "/snapshot")


async def switch(pair, on, confirm="lab4"):
    return await pair.post("/api/link-destinations/lab4", headers=POST, json={"confirm": confirm, "on": on})


async def test_the_snapshot_answers_the_central_admin_link_only(pair):
    resp = await machine_get(pair, offsitecentral.API + "/snapshot", link_headers(CENTRAL_LINK_TOKEN, "mario"))
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    snap = resp.json()
    # the destinations whole (settings, secrets, key), the default, the choices, the inventory; no copy
    assert snap["destinations"]["sftp-a"]["settings"]["pass"] == SFTP_A_PASS
    assert snap["destinations"]["sftp-ws"]["workspace"] == "acme"
    assert snap["destinations"]["sftp-a"]["key"] == destinations.load_destinations(pair.m.destinations_file)[
        "sftp-a"].key
    assert snap["default"]["destination"] == "sftp-a"
    assert snap["instances"]["srv/production"]["destination"] == "sftp-ws"
    assert {(r["server"], r["role"], r["workspace"], r["production"]) for r in snap["inventory"]} == {
        ("srv", "production", "acme", True), ("srv", "test", "acme", False)}
    assert len(snap["machine"]) == 32 and "copies" not in snap
    # never a link with less than admin, a person, a token
    assert (await machine_get(pair, offsitecentral.API + "/snapshot",
                              link_headers(DEV_LINK_TOKEN, role="developer"))).status_code == 403
    assert (await machine_get(pair, offsitecentral.API + "/snapshot",
                              {"Authorization": "Basic YWRtaW46c2VjcmV0"})).status_code in (401, 403)
    assert (await machine_get(pair, offsitecentral.API + "/snapshot",
                              {"Authorization": f"Bearer {TOKEN}"})).status_code == 403
    # every read in the access log, with who asked through the link
    log = json.dumps(pair.machine_app.state.access_log.recent())
    assert "destinations of this machine (snapshot, with their secrets): GET /api/offsite/v1/snapshot -> 200 " \
           "for mario" in log
    assert "-> 403" in log
    assert not any(s in log for s in pair.secrets)


async def test_the_revision_in_info_moves_and_says_no_secret(pair):
    async def revision():
        resp = await machine_get(pair, "/api/info", link_headers(CENTRAL_LINK_TOKEN))
        return resp.json()["offsite_revision"]
    first = await revision()
    assert len(first) == 32 and first == await revision()
    # never to a link with less than admin, a person or a token
    assert "offsite_revision" not in (await machine_get(pair, "/api/info", link_headers(DEV_LINK_TOKEN,
                                                                                         role="developer"))).json()
    assert "offsite_revision" not in (await machine_get(pair, "/api/info", {"Authorization": f"Bearer {TOKEN}"})).json()
    path = pair.m.destinations_file
    found = destinations.load_destinations(path)
    # a password changed: another revision, which says neither
    found["sftp-a"] = _dest("sftp-a", NEW_PASS, key=found["sftp-a"].key)
    destinations.save_destinations(path, found)
    second = await revision()
    assert second != first
    # the same destination made again with another key
    found["sftp-a"] = _dest("sftp-a", NEW_PASS)
    destinations.save_destinations(path, found)
    third = await revision()
    assert third not in (first, second)
    # a choice
    choices = destinations.load_choices(path)
    choices.instances.pop("srv/production")
    destinations.save_choices(path, choices)
    assert await revision() != third
    for value in (first, second, third):
        assert not any(s in value for s in pair.secrets)


async def test_the_switch_keeps_the_file_600_and_off_deletes_it(pair):
    assert not pair.file.exists()
    assert (await pair.get("/api/link-destinations/lab4", headers=ADMIN)).json()["on"] is False
    # the name typed, or nothing
    resp = await switch(pair, True, confirm="lab")
    assert resp.status_code == 400 and not pair.file.exists() and snapshots(pair) == 0
    resp = await switch(pair, True)
    assert resp.status_code == 200, resp.text
    said = resp.json()
    assert said["on"] and said["by"] == "admin" and said["error"] == "" and said["default"] == "sftp-a"
    assert {d["name"] for d in said["destinations"]} == {"sftp-a", "sftp-ws"}
    assert stat.S_IMODE(pair.file.stat().st_mode) == 0o600
    assert stat.S_IMODE(pair.file.parent.stat().st_mode) == 0o700
    kept = json.loads(pair.file.read_text())
    assert kept["destinations"]["sftp-a"]["settings"]["pass"] == SFTP_A_PASS
    assert kept["destinations"]["sftp-ws"]["workspace"] == "acme" and kept["machine"]
    # the read on the machine is in its log with who switched it on
    assert "GET /api/offsite/v1/snapshot -> 200 for admin" in json.dumps(pair.machine_app.state.access_log.recent())
    central_log = json.dumps(pair.app.state.access_log.recent())
    assert "the destinations of lab4 kept on this panel" in central_log
    assert "the destinations of lab4 read through its link" in central_log
    # a developer of this panel never switches it
    dev = {"Authorization": "Basic ZGV2OnNlY3JldA==", "Accept": "application/json", "Origin": f"http://{HOST}"}
    assert (await pair.post("/api/link-destinations/lab4", headers=dev, json={"confirm": "lab4", "on": False}))\
        .status_code == 403
    # a link never keeps them (it is done on the central panel)
    code, data = await pair.app.state.api_hooks["offsite_link"]("status", "lab4", Principal("x", "admin", "link"), "")
    assert code == 403 and "not through a link" in data["error"]
    # off: the file deleted, in the access log
    resp = await switch(pair, False)
    assert resp.status_code == 200 and resp.json() == {"link": "lab4", "on": False, "deleted": True}
    assert not pair.file.exists()
    assert "the destinations of lab4 no more kept on this panel" in json.dumps(pair.app.state.access_log.recent())
    # a link whose machine reads it with less than admin: switched on, and the reason said
    resp = await pair.post("/api/link-destinations/lab4dev", headers=POST, json={"confirm": "lab4dev", "on": True})
    assert resp.status_code == 200 and "admin role" in resp.json()["error"]


async def test_the_rest_api_and_mcp_switch_it_the_same(pair):
    made = await pair.post("/api/access/tokens/save", headers=POST, json={"name": "boss", "role": "admin", "new": True})
    bearer = {"Authorization": f"Bearer {made.json()['token']}", "Accept": "application/json"}
    ci = await pair.post("/api/access/tokens/save", headers=POST,
                         json={"name": "ci-bot", "role": "admin", "new": True, "ci": True})
    ci_bearer = {"Authorization": f"Bearer {ci.json()['token']}", "Accept": "application/json"}
    v1 = apiv1.PREFIX + "/links/lab4/destinations"
    assert (await pair.get(v1, headers=bearer)).json()["on"] is False
    assert (await pair.post(v1, headers=bearer, json={"confirm": "x", "on": True})).json()["error"]["code"] == \
        "confirm_required"
    assert (await pair.post(v1, headers=ci_bearer, json={"confirm": "lab4", "on": True})).json()["error"]["code"] \
        == "forbidden"
    resp = await pair.post(v1, headers=bearer, json={"confirm": "lab4", "on": True})
    assert resp.status_code == 200 and resp.json()["on"] and pair.file.exists()
    tools = {**MCP_HEADERS, **bearer}
    status = await call(pair, "link_destinations_status", headers=tools, link="lab4")
    assert status["on"] and len(status["destinations"]) == 2
    assert "confirm_required" in (await call(pair, "keep_link_destinations", headers=tools, link="lab4",
                                             confirm="x", on=False))["error"]
    off = await call(pair, "keep_link_destinations", headers=tools, link="lab4", confirm="lab4", on=False)
    assert off["deleted"] and not pair.file.exists()
    log = json.dumps(pair.app.state.access_log.recent())
    assert log.count("the destinations of lab4 kept on this panel") == 1
    assert "the destinations of lab4 no more kept on this panel" in log


async def test_a_write_through_the_link_is_read_at_once_a_change_there_at_the_next_look(pair):
    await switch(pair, True)
    asked = snapshots(pair)
    # a destination added on the machine's page through the link: the copy here has it before the answer
    resp = await pair.post("/links/lab4/api/destinations/save", headers=POST, json={
        "name": "sftp-b", "kind": "sftp", "path": "vault/b", "new": True,
        "settings": {"host": "172.30.0.10", "user": "omnia", "pass": NEW_PASS}})
    assert resp.status_code == 200, resp.text
    assert snapshots(pair) == asked + 1
    kept = json.loads(pair.file.read_text())
    assert kept["destinations"]["sftp-b"]["settings"]["pass"] == NEW_PASS
    # a read that changes nothing there: no other snapshot
    await pair.get("/links/lab4/api/destinations", headers=ADMIN)
    assert snapshots(pair) == asked + 1
    # the look every 10 minutes: the same revision, no snapshot read
    await pair.app.state.offsite_refresh("lab4", "offsite-round", "a test")
    assert snapshots(pair) == asked + 1
    # a change made on the machine itself: read at the next look, by its revision
    path = pair.m.destinations_file
    found = destinations.load_destinations(path)
    found["sftp-c"] = _dest("sftp-c", NEW_PASS)
    destinations.save_destinations(path, found)
    said = await pair.app.state.offsite_refresh("lab4", "offsite-round", "a test")
    assert snapshots(pair) == asked + 2 and "sftp-c" in {d["name"] for d in said["destinations"]}
    assert "GET /api/offsite/v1/snapshot -> 200 for offsite-round" in json.dumps(
        pair.machine_app.state.access_log.recent())
    # an instance's destination chosen through the central's MCP on the machine (call_linked): read at once too
    made = await pair.post("/api/access/tokens/save", headers=POST, json={"name": "boss", "role": "admin", "new": True})
    tools = {**MCP_HEADERS, "Authorization": f"Bearer {made.json()['token']}"}
    resp = await rpc(pair, "tools/call", {"name": "call_linked", "arguments": {
        "link": "lab4", "tool": "set_instance_destination",
        "arguments": {"server_name": "srv", "role": "production", "destination": "sftp-c"}}}, headers=tools)
    assert resp.status_code == 200 and not resp.json()["result"].get("isError"), resp.text
    assert json.loads(pair.file.read_text())["instances"]["srv/production"]["destination"] == "sftp-c"
    assert snapshots(pair) == asked + 3


async def test_a_switched_off_link_is_never_read_and_the_proxy_refuses_api_offsite(pair):
    await pair.app.state.offsite_refresh("lab4", "offsite-round", "a test")
    await pair.post("/links/lab4/api/destinations/default", headers=POST, json={"destination": ""})
    assert snapshots(pair) == 0 and not pair.file.exists()
    for path in ("/links/lab4/api/offsite/v1/snapshot", "/links/lab4/api/offsite/v1/../v1/snapshot",
                 "/links/lab4/api/%6Fffsite/v1/snapshot", "/links/lab4/api/offsite"):
        assert (await pair.get(path, headers=ADMIN)).status_code == 404, path
    assert snapshots(pair) == 0


def test_the_keys_that_change_and_the_workspaces_taken_away():
    now = datetime.datetime(2026, 11, 30, 10, 0)
    first = {"sftp-a": _dest("sftp-a", SFTP_A_PASS), "sftp-ws": _dest("sftp-ws", SFTP_WS_PASS, "acme")}
    machine = "0" * 32

    def snap(found):
        return offsitecentral.checked({"format": 1, "machine": machine, "revision": "r", "default": None,
                                       "instances": {}, "inventory": [],
                                       "destinations": {n: d.to_dict() for n, d in found.items()}})
    record = {"on": {"at": "x", "by": "admin"}}
    changed = offsitecentral.merge(record, snap(first), now)
    assert changed["added"] == ["sftp-a", "sftp-ws"] and record["superseded"] == []
    # sftp-a made again with another key, sftp-ws of acme made again too
    again = {"sftp-a": _dest("sftp-a", SFTP_A_PASS), "sftp-ws": _dest("sftp-ws", SFTP_WS_PASS, "acme")}
    changed = offsitecentral.merge(record, snap(again), now + datetime.timedelta(days=1))
    assert changed["superseded"] == ["sftp-a", "sftp-ws"]
    old_a = next(s for s in record["superseded"] if s["name"] == "sftp-a")
    assert old_a["key"] == first["sftp-a"].key and old_a["last_seen"] == "2026-11-30T10:00:00"
    assert record["destinations"]["sftp-a"]["key"] == again["sftp-a"].key
    # the keys to try for a copy of sftp-a: now, then the one of before of the same place
    assert [k["key"] for k in offsitecentral.keys_for(record, "sftp-a")] == [again["sftp-a"].key, first["sftp-a"].key]
    # the workspace's destination taken away by the customer: deleted at once, its keys of before too
    changed = offsitecentral.merge(record, snap({"sftp-a": again["sftp-a"]}), now + datetime.timedelta(days=2))
    assert changed["revoked"] == ["sftp-ws"]
    assert "sftp-ws" not in record["destinations"]
    assert not any(s["name"] == "sftp-ws" for s in record["superseded"])
    assert SFTP_WS_PASS not in json.dumps(record) and first["sftp-ws"].key not in json.dumps(record)
    # the machine's key of before: kept 13 months after it was last seen, then gone
    offsitecentral.merge(record, snap({"sftp-a": again["sftp-a"]}), now + datetime.timedelta(days=395))
    assert any(s["key"] == first["sftp-a"].key for s in record["superseded"])
    changed = offsitecentral.merge(record, snap({"sftp-a": again["sftp-a"]}), now + datetime.timedelta(days=397))
    assert changed["expired"] == ["sftp-a"] and record["superseded"] == []
    # a machine destination deleted there: its last key stays, superseded
    changed = offsitecentral.merge(record, snap({}), now + datetime.timedelta(days=398))
    assert changed["superseded"] == ["sftp-a"] and record["superseded"][0]["key"] == again["sftp-a"].key
    # what is said of it: no setting, no secret, no key
    said = json.dumps(offsitecentral.said(record))
    assert again["sftp-a"].key not in said and SFTP_A_PASS not in said and "172.30.0.9" not in said


def test_a_snapshot_not_one_is_refused_whole():
    good = {"format": 1, "machine": "", "revision": "r", "default": None, "instances": {}, "inventory": [],
            "destinations": {"sftp-a": _dest("sftp-a", SFTP_A_PASS).to_dict()}}
    assert offsitecentral.checked(good)["destinations"]["sftp-a"].settings["pass"] == SFTP_A_PASS
    for bad in ({**good, "format": 2}, {**good, "machine": "../x"}, {**good, "destinations": []},
                {**good, "destinations": {"../x": good["destinations"]["sftp-a"]}},
                {**good, "destinations": {"sftp-a": {**good["destinations"]["sftp-a"], "key": "nope"}}},
                {**good, "default": {"destination": "nope"}}, {**good, "instances": {"x": {"destination": "a"}}},
                {**good, "inventory": [{"server": "a\nb", "role": "production"}]}):
        with pytest.raises(offsitecentral.SnapshotError):
            offsitecentral.checked(bad)


async def test_the_central_backup_carries_the_copy_and_a_restore_brings_it_back(pair, tmp_path):
    await switch(pair, True)
    kept = pair.file.read_bytes()
    archive = tmp_path / "state.tar.gz"
    manifest = centralbackup.build_archive(pair.central, None, archive, "now", "v")
    assert manifest["slots"]["machine_destinations"] == {"folder": True, "files": ["lab4.json"]}
    key = centralbackup.new_key("abcde-fghjk-mnpqr-stuvw-xyz23-45678")
    centralbackup.seal(key, archive, tmp_path / "b.occb", {"made": "now"})
    # the copy itself is not readable in the sealed file
    assert SFTP_A_PASS.encode() not in (tmp_path / "b.occb").read_bytes()
    conf = tmp_path / "fresh"
    conf.mkdir()
    fresh = parse_settings({"auth": {"users": {"admin": USER_HASH}}, "jobs_dir": str(conf / "jobs"),
                            "servers_file": "servers.yaml", "backup_dir": str(tmp_path / "cb2")}, base_dir=conf)
    found = centralbackup.restore(tmp_path / "b.occb", "abcde-fghjk-mnpqr-stuvw-xyz23-45678", fresh,
                                  conf / "omniacli.yaml")
    assert "machine_destinations" in found["restored"]
    back = conf / offsitecentral.FOLDER / "lab4.json"
    assert back.read_bytes() == kept
    assert stat.S_IMODE(back.stat().st_mode) == 0o600 and stat.S_IMODE(back.parent.stat().st_mode) == 0o700


async def test_a_link_deleted_or_renamed_takes_its_copy_with_it(pair):
    await switch(pair, True)
    resp = await pair.post("/api/links/rename", headers=POST, json={"name": "lab4", "new_name": "lab4b"})
    assert resp.status_code == 200, resp.text
    moved = pair.file.with_name("lab4b.json")
    assert not pair.file.exists() and json.loads(moved.read_text())["link"] == "lab4b"
    assert stat.S_IMODE(moved.stat().st_mode) == 0o600
    assert (await pair.post("/api/links/delete", headers=POST, json={"name": "lab4b"})).status_code == 200
    assert not moved.exists()


async def test_no_secret_by_value_in_pages_answers_and_logs(pair):
    await switch(pair, True)
    await pair.post("/links/lab4/api/destinations/default", headers=POST, json={"destination": "sftp-a"})
    made = await pair.post("/api/access/tokens/save", headers=POST, json={"name": "boss", "role": "admin", "new": True})
    bearer = {"Authorization": f"Bearer {made.json()['token']}", "Accept": "application/json"}
    page = await pair.get("/links", headers={**ADMIN, "Accept": "text/html"})
    assert page.status_code == 200 and "Destinations kept here: 2" in page.text and "data-offsite=\"on\"" in page.text
    shown = [page.text,
             (await pair.get("/api/link-destinations/lab4", headers=ADMIN)).text,
             (await pair.get(apiv1.PREFIX + "/links/lab4/destinations", headers=bearer)).text,
             json.dumps(await call(pair, "link_destinations_status", headers={**MCP_HEADERS, **bearer}, link="lab4")),
             (await pair.get("/links/lab4/api/info", headers=ADMIN)).text,
             json.dumps(pair.app.state.access_log.recent()), json.dumps(pair.machine_app.state.access_log.recent()),
             *(json.dumps(j.lines) for j in pair.app.state.jobs.recent(100)),
             *(json.dumps(j.lines) for j in pair.machine_app.state.jobs.recent(100))]
    for text in shown:
        assert not any(s in text for s in pair.secrets), text[:200]
    # the Italian of the switch
    italian = await pair.get("/links", headers={**ADMIN, "Accept": "text/html", "Cookie": "omniacli_lang=it"})
    assert "Destinazioni tenute qui: 2" in italian.text and "Non tenere più le destinazioni…" in italian.text

