# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The logins of Odoo's users on this branch: odoologins.py (shared as it is
with the branch of the instances' monitor), read from the instances' logs
by odoologinsreader.py, the route and the panel for the instance's admins."""

import time

from omniacli import odoolog, odoologins

from .test_app import AUTH, client  # noqa: F401 - the client fixture
from .test_workspaces import post_as, workspaces  # noqa: F401 - the workspaces fixture

USERS = "odoo.addons.base.models.res_users"


def stamp(t: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t))


def login(t: int, ok=True, who="mario.rossi@example.com", ip="198.51.100.7") -> str:
    word = "successful" if ok else "failed"
    return f"{stamp(t)},101 14 INFO acme {USERS}: Login {word} for login:{who} from {ip}"


def test_the_records_and_a_forged_one():
    assert odoologins.parse(USERS, "Login successful for db:acme login:admin from 203.0.113.9", 5) == {
        "t": 5, "ok": True, "login": "admin", "ip": "203.0.113.9"}
    assert odoologins.parse(USERS, "Login successful for login:admin from n/a", 5) is None
    forged = odoologins.parse(USERS, "Login successful for login:admin from 10.0.0.1 from 198.51.100.66", 5)
    assert forged["ok"] is False and forged["ip"] == "198.51.100.66"
    counter = odoolog.Counter()
    counter.line(login(1_800_000_000))
    assert counter.logins[0]["login"] == "mario.rossi@example.com"


def test_the_archive_and_the_statistics(tmp_path):
    archive = odoologins.LoginArchive(tmp_path, keep_days=2)
    now = 1_800_000_000
    archive.add("srv/production", [{"t": now - 3 * 86400, "ok": True, "login": "old", "ip": "10.0.0.1"},
                                   {"t": now - 50, "ok": False, "login": "b", "ip": "10.0.0.2"},
                                   {"t": now - 100, "ok": True, "login": "a", "ip": "203.0.113.1"}], now=now)
    events = archive.events("srv/production", 0, now)
    assert [e["login"] for e in events] == ["a", "b"]
    found = odoologins.stats(events, "24h", now=now)
    assert found["totals"] == {"ok": 1, "failed": 1, "people": 1, "addresses": 2}
    assert [e["login"] for e in found["recent"]] == ["b", "a"] and found["recent"][0]["private"]
    for key in ("../x/production", "acme/.."):
        try:
            archive.folder(key)
        except ValueError:
            continue
        raise AssertionError(key)


async def test_the_reader_the_route_and_the_panel(workspaces, client, env):  # noqa: F811
    app = client.app
    reader = app.state.logins_reader
    log = env["settings"].instance("srv", "production").log_file
    # the first read starts with the last lines of the log, as the Log page does
    await reader.round()
    now = int(time.time())
    with open(log, "a") as fh:
        fh.write(login(now - 120) + "\n" + login(now - 60, ok=False, who="<b>eva</b>", ip="198.51.100.8") + "\n")
    await reader.round()
    await reader.round()  # read again from where it was: nothing twice
    # both instances of srv share the fixture's log file
    assert len(app.state.odoo_logins.events("srv/production", now - 3600, now)) == 2
    for headers in ({"Authorization": AUTH}, post_as("mario")):
        resp = await client.get("/api/servers/srv/production/logins?period=24h", headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["totals"] == {"ok": 1, "failed": 1, "people": 1, "addresses": 2} and data["read"] is True
        assert [e["login"] for e in data["recent"]] == ["<b>eva</b>", "mario.rossi@example.com"]
    assert (await client.get("/api/servers/srv/production/logins", headers=post_as("luca"))).status_code == 403
    resp = await client.get("/api/servers/srv/production/logins?period=1y", headers={"Authorization": AUTH})
    assert resp.status_code == 400
    page = (await client.get("/servers/srv", headers={"Authorization": AUTH})).text
    assert "Logins to Odoo" in page and "/api/servers/srv/production/logins" in page
    assert "Logins to Odoo" not in (await client.get("/servers/srv", headers=post_as("luca"))).text
