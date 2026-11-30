# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 4 after its review (1d743e5): the copy of a machine's destinations is never kept under another
machine (the link's address changed, a snapshot of another id, a link gone from links.yaml); a switch turned off and a
revocation are never brought back by a restore of the central's backup; a superseded key is kept as long as a copy at
its place may need it, by the machine's listing; a snapshot of any shape is refused with its reason, never a 500;
a link's name has one rule for the copy, a rename into a name the copy cannot follow is refused; nothing of a copy
is left beside the folder when the switch goes off."""

import datetime
import json

import httpx

from omniacli import centralbackup, destinations, offsitecentral
from omniacli.app import create_app
from omniacli.offsite import Listed, _fingerprint

from .test_offsite_central import CENTRAL_LINK_TOKEN, POST, SFTP_A_PASS, SFTP_WS_PASS, _dest, pair, snapshots, switch  # noqa: F401

PASSPHRASE = "abcde-fghjk-mnpqr-stuvw-xyz23-45678"
OTHER_ID = "f" * 32


def log_of(app) -> str:
    return json.dumps(app.state.access_log.recent())


async def test_a_link_saved_with_another_address_loses_its_copy(pair):
    await switch(pair, True)
    # the token changed, the same address: the same machine, the copy stays
    resp = await pair.post("/api/links/save", headers=POST, json={"name": "lab4", "url": "http://machine.test",
                                                                  "token": "another-token-of-the-same-machine-01"})
    assert resp.status_code == 200, resp.text
    assert pair.file.exists()
    # another address: perhaps another machine; the copy goes, with the reason
    resp = await pair.post("/api/links/save", headers=POST, json={"name": "lab4", "url": "http://other-machine.test",
                                                                  "token": ""})
    assert resp.status_code == 200, resp.text
    assert not pair.file.exists()
    assert "the copy of the destinations of lab4 deleted with the address of its link" in log_of(pair.app)
    assert pair.app.state.offsite_ledger.load()["off"]["lab4"]


async def test_a_snapshot_of_another_machine_is_never_taken(pair):
    await switch(pair, True)
    kept = json.loads(pair.file.read_text())
    real = (await httpx.AsyncClient(transport=httpx.ASGITransport(app=pair.machine_app), base_url="http://m").get(
        offsitecentral.API + "/snapshot", headers={"Authorization": "Bearer central-admin-link-token-for-destinations",
                                                   "X-OmniaCLI-Role-Cap": "admin", "X-OmniaCLI-User": "x"})).json()
    other = {**real, "machine": OTHER_ID,
             "destinations": {**real["destinations"], "theirs": _dest("theirs", "Their-Secret-pw-4411").to_dict()}}
    pair.machine.answer[offsitecentral.API + "/snapshot"] = lambda: httpx.Response(200, json=other)
    said = await pair.app.state.offsite_refresh("lab4", "offsite-round", "a test", force=True)
    assert "another machine" in said["error"]
    after = json.loads(pair.file.read_text())
    assert after["destinations"].keys() == kept["destinations"].keys() and after["machine"] == kept["machine"]
    assert "Their-Secret-pw-4411" not in pair.file.read_text() and after["superseded"] == []


async def test_a_copy_of_a_link_no_more_in_links_yaml_goes_at_the_start(pair):
    await switch(pair, True)
    ghost = pair.file.with_name("ghost.json")
    ghost.write_bytes(pair.file.read_bytes())
    again = create_app(pair.central)
    assert not ghost.exists() and pair.file.exists()
    assert "the copy of the destinations of ghost deleted: no link ghost any more" in log_of(again)


def _backup(pair, tmp_path, name):
    key = centralbackup.new_key(PASSPHRASE)
    archive = tmp_path / f"{name}.tar.gz"
    centralbackup.build_archive(pair.central, None, archive, "now", "v")
    centralbackup.seal(key, archive, tmp_path / f"{name}.occb", {"made": "now"})
    return tmp_path / f"{name}.occb"


async def test_a_restore_never_brings_back_a_switch_turned_off(pair, tmp_path):
    await switch(pair, True)
    before = _backup(pair, tmp_path, "on")
    await switch(pair, False)
    config = tmp_path / "omniacli.yaml"
    found = centralbackup.restore(before, PASSPHRASE, pair.central, config, replace=True)
    assert "machine_destinations" in found["restored"]
    assert not pair.file.exists()
    assert pair.app.state.offsite_ledger.load()["off"]["lab4"]
    # switched on again, and a backup made then: its restore keeps it (the switch of then is newer than the off)
    await switch(pair, True)
    after = _backup(pair, tmp_path, "on-again")
    centralbackup.restore(after, PASSPHRASE, pair.central, config, replace=True)
    assert pair.file.exists()


async def test_a_restore_never_brings_back_a_destination_revoked(pair, tmp_path):
    await switch(pair, True)
    before = _backup(pair, tmp_path, "with-ws")
    choices = destinations.load_choices(pair.m.destinations_file)
    choices.instances.pop("srv/production")
    destinations.save_choices(pair.m.destinations_file, choices)
    resp = await pair.post("/links/lab4/api/workspaces/acme/destinations/delete", headers=POST, json={"name": "sftp-ws"})
    assert resp.status_code == 200, resp.text
    assert "sftp-ws" not in json.loads(pair.file.read_text())["destinations"]
    # a panel installed again, its ledger restored with a newer backup, then the backup of before
    newer = _backup(pair, tmp_path, "after")
    config = tmp_path / "omniacli.yaml"
    centralbackup.restore(newer, PASSPHRASE, pair.central, config, replace=True)
    centralbackup.restore(before, PASSPHRASE, pair.central, config, replace=True)
    restored = pair.file.read_text()
    assert "sftp-ws" not in json.loads(restored)["destinations"] and SFTP_WS_PASS not in restored
    assert SFTP_A_PASS in restored


def test_a_superseded_key_is_kept_while_a_copy_at_its_place_may_need_it():
    machine = "0" * 32

    def snap(found, at, oldest):
        return offsitecentral.checked({"format": 1, "machine": machine, "revision": "r", "at": at, "default": None,
                                       "instances": {}, "inventory": [],
                                       "destinations": {n: d.to_dict() for n, d in found.items()},
                                       "places": {n: {"oldest": oldest} for n in found}})
    now = datetime.datetime(2026, 11, 30, 10, 0)
    first = _dest("sftp-a", SFTP_A_PASS)
    record = {"on": {"at": "x", "by": "admin"}}
    offsitecentral.merge(record, snap({"sftp-a": first}, "2026-11-30T11:00:00", "2026-01-10T02:00:00"), now)
    # made again on 01/12 with another key: a backup by hand of 10/01 is still there, born before
    again = _dest("sftp-a", SFTP_A_PASS)
    offsitecentral.merge(record, snap({"sftp-a": again}, "2026-12-01T11:00:00", "2026-01-10T02:00:00"), now)
    assert [s["superseded"] for s in record["superseded"]] == ["2026-12-01T11:00:00"]
    # two years on, the copy by hand is still there: the key stays (no fixed time)
    offsitecentral.merge(record, snap({"sftp-a": again}, "2028-12-01T11:00:00", "2026-01-10T02:00:00"),
                         now + datetime.timedelta(days=730))
    assert [s["key"] for s in record["superseded"]] == [first.key]
    said = offsitecentral.said(record)["superseded"][0]
    assert said["oldest_there"] == "2026-01-10T02:00:00" and "key" not in said
    # the listing not read yet: kept
    changed = offsitecentral.merge(record, snap({"sftp-a": again}, "2028-12-02T11:00:00", None), now)
    assert changed["dropped"] == [] and len(record["superseded"]) == 1
    # every copy there born after it was superseded (the old ones deleted by hand): nothing it can open, dropped
    changed = offsitecentral.merge(record, snap({"sftp-a": again}, "2028-12-03T11:00:00", "2026-12-02T02:00:00"), now)
    assert changed["dropped"] == ["sftp-a"] and record["superseded"] == []
    # a destination deleted on the machine: nobody lists its place for this panel, its key stays
    offsitecentral.merge(record, snap({}, "2028-12-04T11:00:00", None), now)
    assert [s["key"] for s in record["superseded"]] == [again.key]
    offsitecentral.merge(record, snap({}, "2031-12-04T11:00:00", None), now + datetime.timedelta(days=1500))
    assert [s["key"] for s in record["superseded"]] == [again.key]
    # the oldest copy of a listing: by the stamps of the names, whoever made it; facts and other files are no copy
    assert offsitecentral.oldest_copy({"srv/production": {
        "db_20260110_020000.zip.ocpf": (1, ""), "db_20260110_020000.zip.ocpf.facts": (1, ""),
        "db_20250101_000000.zip.part": (1, "")}, "x": {"db_20261101_020000.zip.ocpf": (1, "")}}) == \
        "2026-01-10T02:00:00"
    assert offsitecentral.oldest_copy({}) == ""


async def test_the_machine_says_the_oldest_copy_of_each_destination(pair):
    queue = pair.machine_app.state.offsite_queue
    found = destinations.load_destinations(pair.m.destinations_file)
    resp = await httpx.AsyncClient(transport=httpx.ASGITransport(app=pair.machine_app), base_url="http://m").get(
        offsitecentral.API + "/snapshot", headers={"Authorization": "Bearer central-admin-link-token-for-destinations",
                                                   "X-OmniaCLI-Role-Cap": "admin", "X-OmniaCLI-User": "x"})
    snap = resp.json()
    # not listed yet: None, and asked in the background
    assert snap["places"] == {"sftp-a": {"oldest": None}, "sftp-ws": {"oldest": None}} and snap["at"]
    queue.listings._found["sftp-a"] = (_fingerprint(found["sftp-a"]), Listed(
        0.0, "now", {"srv/production": {"db_20260301_020000.zip.ocpf": (5, "")}}))
    snap = (await httpx.AsyncClient(transport=httpx.ASGITransport(app=pair.machine_app), base_url="http://m").get(
        offsitecentral.API + "/snapshot", headers={"Authorization": "Bearer central-admin-link-token-for-destinations",
                                                   "X-OmniaCLI-Role-Cap": "admin", "X-OmniaCLI-User": "x"})).json()
    assert snap["places"]["sftp-a"] == {"oldest": "2026-03-01T02:00:00"}


async def test_a_snapshot_of_any_shape_is_refused_with_its_reason(pair):
    good = {"format": 1, "machine": "", "revision": "r", "default": None, "instances": {}, "inventory": [],
            "destinations": {"sftp-a": _dest("sftp-a", SFTP_A_PASS).to_dict()}}
    for bad in ({**good, "default": {"destination": ["a"]}}, {**good, "instances": {"a/b": {"destination": ["x"]}}},
                {**good, "places": {"sftp-a": {"oldest": 5}}}, {**good, "places": []}):
        try:
            offsitecentral.checked(bad)
        except offsitecentral.SnapshotError:
            continue
        raise AssertionError(bad)
    # nested deeper than any parser: the switch answers, with the reason, and the loop writes it
    deep = b"[" * 200000 + b"]" * 200000
    pair.machine.answer[offsitecentral.API + "/snapshot"] = lambda: httpx.Response(200, content=deep)
    resp = await switch(pair, True)
    assert resp.status_code == 200 and "did not answer JSON" in resp.json()["error"]
    bad_default = {**good, "default": {"destination": ["a"]}}
    pair.machine.answer[offsitecentral.API + "/snapshot"] = lambda: httpx.Response(200, json=bad_default)
    said = await pair.app.state.offsite_refresh("lab4", "offsite-round", "a test", force=True)
    assert "does not take" in said["error"]
    assert "does not take" in json.loads(pair.file.read_text())["read"]["error"]


async def test_one_name_rule_for_a_link_and_its_copy(pair):
    long_ok, too_long = "l" * 150, "m" * 230
    for name in (long_ok, too_long):
        made = await pair.post("/api/links/save", headers=POST, json={
            "name": name, "url": "http://machine.test", "token": CENTRAL_LINK_TOKEN, "new": True})
        assert made.status_code == 200, made.text
    on = await pair.post(f"/api/link-destinations/{long_ok}", headers=POST, json={"confirm": long_ok, "on": True})
    assert on.status_code == 200 and on.json()["on"], on.text
    refused = await pair.post(f"/api/link-destinations/{too_long}", headers=POST,
                              json={"confirm": too_long, "on": True})
    assert refused.status_code == 400 and "characters at most" in refused.json()["error"]
    assert (await pair.get(f"/api/link-destinations/{too_long}", headers=POST)).json()["on"] is False
    # a link with a copy is never renamed into a name the copy cannot follow; into one it can, the copy follows
    resp = await pair.post("/api/links/rename", headers=POST, json={"name": long_ok, "new_name": "n" * 230})
    assert resp.status_code == 400 and "characters at most" in resp.json()["error"]
    folder = pair.file.parent
    assert (folder / f"{long_ok}.json").exists()
    resp = await pair.post("/api/links/rename", headers=POST, json={"name": long_ok, "new_name": "short"})
    assert resp.status_code == 200 and (folder / "short.json").exists()
    assert not (folder / f"{long_ok}.json").exists()


async def test_nothing_of_a_copy_is_left_when_the_switch_goes_off(pair):
    await switch(pair, True)
    left = pair.file.with_name("lab4.json.0a1b2c3d.tmp")
    left.write_bytes(pair.file.read_bytes())
    await switch(pair, False)
    assert not pair.file.exists() and not left.exists()
    assert list(pair.file.parent.iterdir()) == []
