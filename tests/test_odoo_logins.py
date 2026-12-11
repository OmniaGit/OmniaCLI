# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The logins of Odoo's users (odoologins.py): Odoo 16 to 20's records read
from the log the monitor reads, a forged record not taken for a success,
their archive a file a day kept KEEP_DAYS, the statistics of a period, and
the route for the instance's admins only."""

import json
import os
import time
from pathlib import Path

from omniacli import instancelog, odoolog, odoologins
from omniacli.instancemonitor import InstanceHistory

from .test_app import AUTH, client  # noqa: F401 - the client fixture
from .test_instance_log import NOW, _Inst, _write, access, record
from .test_workspaces import post_as, workspaces  # noqa: F401 - the workspaces fixture

USERS = "odoo.addons.base.models.res_users"


def login(t: int, ok=True, who="mario.rossi@example.com", ip="198.51.100.7", db="acme", old=False) -> str:
    """Odoo 16 and 18 write the database in the message, 19 and 20 do not."""
    word = "successful" if ok else "failed"
    message = f"Login {word} for db:{db} login:{who} from {ip}" if old else f"Login {word} for login:{who} from {ip}"
    return record(t, "INFO", USERS, message, db=db)


def test_the_records_of_odoo_16_to_20():
    assert odoologins.parse(USERS, "Login successful for db:acme login:admin from 203.0.113.9", NOW) == {
        "t": NOW, "ok": True, "login": "admin", "ip": "203.0.113.9"}
    assert odoologins.parse(USERS, "Login failed for login:a b@x.it from 2001:db8::1", NOW) == {
        "t": NOW, "ok": False, "login": "a b@x.it", "ip": "2001:db8::1"}
    # another logger, another message, an address that is none: nothing
    assert odoologins.parse("odoo.http", "Login successful for login:admin from 203.0.113.9", NOW) is None
    assert odoologins.parse(USERS, "Login successful for login:admin", NOW) is None
    assert odoologins.parse(USERS, "Login successful for login:admin from n/a", NOW) is None
    # a name a failed login made to write a record of its own: Odoo appends the real address, never a success
    forged = odoologins.parse(USERS, "Login successful for login:admin from 10.0.0.1 from 198.51.100.66", NOW)
    assert forged["ok"] is False and forged["ip"] == "198.51.100.66"
    assert len(odoologins.parse(USERS, "Login failed for login:" + "x" * 500 + " from 10.0.0.1", NOW)["login"]) == \
        odoologins.LOGIN_MOST


def test_the_counter_picks_them_out_of_the_log_and_counts_nothing_of_them():
    counter = odoolog.Counter()
    for line in [access(NOW + 1, path="/web/login", status=303), login(NOW + 2, old=True),
                 login(NOW + 3, ok=False, who="eva", ip="203.0.113.5"),
                 "\x1b[1;32m" + login(NOW + 4) + "\x1b[0m"]:
        counter.line(line)
    assert [(e["ok"], e["login"], e["ip"]) for e in counter.logins] == [
        (True, "mario.rossi@example.com", "198.51.100.7"), (False, "eva", "203.0.113.5"),
        (True, "mario.rossi@example.com", "198.51.100.7")]
    assert counter.spans[NOW]["rq"] == 1 and counter.spans[NOW]["ln"] == 4


def test_the_archive_a_file_a_day_its_own_and_kept_keep_days(tmp_path):
    archive = odoologins.LoginArchive(tmp_path / "logins", keep_days=2)
    day = 86400
    events = [{"t": NOW - 3 * day, "ok": True, "login": "old", "ip": "10.0.0.1"},
              {"t": NOW - day, "ok": True, "login": "a", "ip": "10.0.0.1"},
              {"t": NOW, "ok": False, "login": "b", "ip": "10.0.0.2"},
              {"t": NOW + 3600, "ok": True, "login": "future", "ip": "10.0.0.3"}]
    assert archive.add("acme/production", events, now=NOW) == 2
    folder = tmp_path / "logins" / "acme" / "production"
    assert sorted(p.name for p in folder.iterdir()) == [odoologins.day_of(NOW - day) + ".jsonl",
                                                        odoologins.day_of(NOW) + ".jsonl"]
    assert oct(folder.stat().st_mode & 0o777) == "0o700"
    assert all(oct(p.stat().st_mode & 0o777) == "0o600" for p in folder.iterdir())
    assert [e["login"] for e in archive.events("acme/production", 0, NOW)] == ["a", "b"]
    # two days later the first one goes
    archive.add("acme/production", [{"t": NOW + 2 * day, "ok": True, "login": "c", "ip": "10.0.0.1"}], now=NOW + 2 * day)
    assert [e["login"] for e in archive.events("acme/production", 0, NOW + 2 * day)] == ["b", "c"]
    for key in ("../x/production", "acme/..", "a/b/c"):
        try:
            archive.folder(key)
        except ValueError:
            continue
        raise AssertionError(key)


def test_the_statistics_of_a_period():
    events = [{"t": NOW - 3600 * h, "ok": h % 3 != 0, "login": f"u{h % 2}", "ip": f"203.0.113.{h % 4}"}
              for h in range(1, 30)]
    events += [{"t": NOW - 60 - i, "ok": False, "login": f"guess{i}", "ip": "198.51.100.99"} for i in range(12)]
    found = odoologins.stats(events, "24h", now=NOW)
    in_day = [e for e in events if e["t"] >= NOW - 86400]
    assert found["totals"]["ok"] + found["totals"]["failed"] == len(in_day)
    assert found["totals"]["people"] == 2 and found["step"] == 3600
    assert sum(b["ok"] + b["failed"] for b in found["series"]) == len(in_day)
    assert found["failing"][0]["ip"] == "198.51.100.99" and found["failing"][0]["failed"] == 12
    assert found["failing"][0]["logins"] == 12 and len(found["failing"]) == 1
    assert found["recent"][0]["t"] == max(e["t"] for e in in_day) and len(found["recent"]) == min(len(in_day), odoologins.RECENT)
    assert found["people"][0]["login"] in ("u0", "u1")
    week = odoologins.stats(events, "7d", now=NOW)
    assert week["step"] == 86400 and week["totals"]["failed"] >= found["totals"]["failed"]
    assert odoologins.stats([], "7d", now=NOW)["totals"] == {"ok": 0, "failed": 0, "people": 0, "addresses": 0}
    assert odoologins.private("10.213.4.1") and odoologins.private("127.0.0.1") and not odoologins.private("8.8.8.8")


async def test_the_reader_keeps_them_apart_from_the_history(tmp_path):
    history = InstanceHistory(tmp_path / "monitor")
    reader = instancelog.InstanceLog(settings=None, history=history)
    reader.logins = odoologins.LoginArchive(tmp_path / "logins")
    log = tmp_path / "odoo.log"
    _write(log, [])
    inst = _Inst(log)
    await reader.read(inst, now=NOW)
    _write(log, [login(NOW + 10), login(NOW + 20, ok=False, ip="198.51.100.66")])
    await reader.read(inst, now=NOW + 100)
    events = reader.logins.events(inst.key, 0, NOW + 100)
    assert [(e["ok"], e["ip"]) for e in events] == [(True, "198.51.100.7"), (False, "198.51.100.66")]
    # the monitor's history and cursor keep none of it
    for path in history.folder(inst.key).iterdir():
        assert "198.51.100" not in path.read_text() and "mario.rossi" not in path.read_text()
    # read again from where it was: nothing twice
    await reader.read(inst, now=NOW + 200)
    assert len(reader.logins.events(inst.key, 0, NOW + 200)) == 2


async def test_the_route_for_the_admins_of_the_instance(workspaces, client):  # noqa: F811
    app = client.app
    archive = app.state.instance_log.logins
    now = int(time.time())
    archive.add("srv/production", [{"t": now - 120, "ok": True, "login": "<b>mario</b>", "ip": "198.51.100.7"},
                                   {"t": now - 60, "ok": False, "login": "eva", "ip": "198.51.100.8"}], now=now)
    for headers in ({"Authorization": AUTH}, post_as("mario")):
        resp = await client.get("/api/servers/srv/production/logins?period=24h", headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["totals"] == {"ok": 1, "failed": 1, "people": 1, "addresses": 2} and data["read"] is True
        assert [e["login"] for e in data["recent"]] == ["eva", "<b>mario</b>"]
    # a user of the workspace: no logins of others
    resp = await client.get("/api/servers/srv/production/logins", headers=post_as("luca"))
    assert resp.status_code == 403
    resp = await client.get("/api/servers/srv/production/logins?period=1y", headers={"Authorization": AUTH})
    assert resp.status_code == 400
    # its section of the Monitoring tab, for its admins only (the page keeps its six tabs)
    page = (await client.get("/servers/srv", headers={"Authorization": AUTH})).text
    assert 'data-mon="logins"' in page and "/api/servers/srv/production/logins" in page
    assert 'data-tab="logins"' not in page
    page = (await client.get("/servers/srv", headers=post_as("luca"))).text
    assert 'data-mon="logins"' not in page
