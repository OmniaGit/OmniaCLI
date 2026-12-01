# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The space of an instance's monitor (UX-018 §3, §5; AD-019 19.4, slice 4): one fixed query a day, read only and
aggregated, through the helper or psql as Odoo connects; a point a day at 05:00 kept 400 days inside the history's
cap and with its folder; a robust growth a day, no forecast under 3 points; the disk that holds the instance and the
day it is full; the cause «Spazio» and its alert grouped by cause; the section for who acts, no path, host, other
database or machine's name for a workspace's people."""

import json
import re
import time
from pathlib import Path

import pytest

from omniacli import composehelper, instancelog, instancemonitor as im, instancespace, monitor as monitor_module
from omniacli import notify, ops
from omniacli.composehelper import SPACE_QUERY
from omniacli.instancemonitor import InstanceHistory

from .test_app import AUTH, client  # noqa: F401 - the client fixture
from .test_instance_log import _monitor
from .test_instance_mail import _statements
from .test_instance_monitor import _feed
from .test_mcp import call
from .test_workspaces import post_as, workspaces  # noqa: F401 - the workspaces fixture

DAY = 86400
GB = 1_000_000_000
MB = 1_000_000


# --- the query ------------------------------------------------------------------------------------------------------

def test_the_space_query_is_one_read_only_aggregate_with_its_select_last():
    """AD-019 19.4 and §8.3: read only, 10 s at most, the SELECT last (psql 12 to 14 print only the last command's
    result); ir_attachment read only in aggregates (no row, no name, no path leaves); the attachments by distinct
    store_fname, never du."""
    assert SPACE_QUERY.startswith("BEGIN TRANSACTION READ ONLY; SET LOCAL statement_timeout = '10s'; ")
    statements = _statements(SPACE_QUERY)
    assert statements[-1].startswith("SELECT json_build_object(") and len(statements) == 4
    assert "pg_database_size(current_database())" in SPACE_QUERY and "GROUP BY store_fname" in SPACE_QUERY
    for read in re.findall(r"SELECT ([^()]*(?:\([^()]*\)[^()]*)*?) FROM ir_attachment", SPACE_QUERY):
        assert re.match(r"(max|count|sum)\(", read.strip()), read
    for word in ("name", "datas", "db_datas", "url", "res_id", "description", "checksum", "pg_ls_dir", "du "):
        assert not re.search(rf"\b{word}\b", SPACE_QUERY.replace("store_fname", "").replace("'base'", "")
                             .replace("WHERE name =", "").replace("pg_database_size", "")), word
    keys = set(re.findall(r"'(\w+)', ", SPACE_QUERY))
    assert keys == {"version", "database", "attachments", "files"}


def test_the_helper_runs_the_fixed_query_and_nothing_of_the_caller(tmp_path, monkeypatch):
    monkeypatch.setattr(composehelper, "services", lambda project: ["odoo", "db"])
    monkeypatch.setattr(composehelper, "psql_options", lambda project, name: ("--user", "postgres"))
    [cmd] = composehelper.commands(tmp_path, "pg-space", ["db", "main"])
    assert cmd[:5] == ["exec", "-T", "--user", "postgres", "db"] and cmd[-2:] == ["main", SPACE_QUERY]
    assert "pg-space" in composehelper.WITH_ARGUMENTS and "machine-pg-space" in composehelper.SCRIPTS
    for script in ("pg-space", "machine-pg-space"):
        assert "PGCONNECT_TIMEOUT=5" in composehelper.SCRIPTS[script] and " -q " in composehelper.SCRIPTS[script]
    for bad in (["db"], ["db", "main", "SELECT 1"], []):
        with pytest.raises(composehelper.HelperError):
            composehelper.commands(tmp_path, "pg-space", bad)
    # a database on another machine (AD-003) and the machine's cluster: from the Odoo service, as Odoo connects
    (tmp_path / ".env").write_text("DB_REMOTE=1\nDB_HOST=pg.example.net\nDB_PORT=5432\n")
    [cmd] = composehelper.commands(tmp_path, "pg-space", ["remote", "main"])
    assert cmd[:3] == ["exec", "-T", "odoo"] and cmd[-2:] == ["main", SPACE_QUERY]
    assert cmd[cmd.index("-c") + 1] == composehelper.SCRIPTS["machine-pg-space"]


async def test_through_the_helper_and_through_psql_as_odoo(tmp_path, monkeypatch, env):
    from omniacli.config import parse_servers
    data = {"type": "docker", "test": {"restart": {"type": "compose", "service": str(tmp_path)}, "repositories": [],
                                       "database": "main"}}
    docker = parse_servers({"s": data})["s"].test
    asked = []

    async def capture(cmd, env=None, timeout=None, **kw):
        asked.append((cmd, env, timeout))
        return 0, 'SET\n{"version" : "19.0.1.3", "database" : 52000000, "attachments" : 8100000000, "files" : 4}'
    monkeypatch.setattr(ops, "capture", capture)
    found = await instancespace.ask(docker)
    assert found["attachments"] == 8_100_000_000 and asked[-1][0][-3:] == ["pg-space", "db", "main"]
    assert asked[-1][1] is None and asked[-1][2] == instancespace.TIMEOUT
    venv = env["settings"].servers["srv"].test
    await instancespace.ask(venv)
    cmd, environ, _ = asked[-1]
    assert cmd[-1] == SPACE_QUERY and "connect_timeout=5" in cmd and environ["PGDATABASE"] == "DB_test"

    async def no_odoo(cmd, env=None, timeout=None, **kw):
        return 1, 'ERROR:  relation "ir_attachment" does not exist'
    monkeypatch.setattr(ops, "capture", no_odoo)
    with pytest.raises(instancespace.NoOdoo):
        await instancespace.ask(docker)


# --- the daily point ------------------------------------------------------------------------------------------------

class _Inst:
    key, server, role = "acme/production", "acme", "production"


def _at(day: int, hour: int) -> int:
    """A time of this machine's clock: day days after 1/3/2027, at hour."""
    return int(time.mktime((2027, 3, 1 + day, hour, 10, 0, 0, 0, -1)))


def _reader(tmp_path, monkeypatch, answers):
    history = InstanceHistory(tmp_path / "monitor")
    asked = []

    async def ask(instance):
        asked.append(instance.key)
        found = answers.pop(0)
        if isinstance(found, Exception):
            raise found
        return found
    monkeypatch.setattr(instancespace, "ask", ask)
    return instancespace.InstanceSpace(history), history, asked


async def test_one_point_a_day_at_5_after_the_backups(tmp_path, monkeypatch):
    """The first point at once (the section has a number the first day), then one a day from 05:00, after the
    night's backups; a read that failed waits an hour, not every round; the point is numbers only, 600."""
    sizes = {"version": "19.0", "database": 3 * GB, "attachments": 8 * GB, "files": 1200}
    space, history, asked = _reader(tmp_path, monkeypatch, [dict(sizes), OSError("no answer"), dict(sizes),
                                                            dict(sizes)])
    key = _Inst.key
    assert space.state(key) == {"at": None, "state": instancespace.NOT_YET}
    assert space.due(key, _at(0, 14))
    await space.read(_Inst(), _at(0, 14))
    assert [p["d"] for p in space.points(key)] == ["2027-03-01"] and space.state(key)["state"] is None
    assert not space.due(key, _at(0, 23)) and not space.due(key, _at(1, 4))
    assert space.due(key, _at(1, 5))
    await space.read(_Inst(), _at(1, 5))
    assert space.state(key)["state"] == instancespace.UNREADABLE and len(space.points(key)) == 1
    assert not space.due(key, _at(1, 5) + 1800) and space.due(key, _at(1, 5) + 3700)
    await space.read(_Inst(), _at(1, 6))
    await space.read(_Inst(), _at(1, 7))  # the same day read again: its last line wins
    found = space.points(key)
    assert [p["d"] for p in found] == ["2027-03-01", "2027-03-02"] and found[-1]["t"] == _at(1, 7)
    assert set(found[-1]) == {"t", "d", "db", "at", "n"} and found[-1]["at"] == 8 * GB
    path = history.folder(key) / instancespace.FILE
    assert path.stat().st_mode & 0o777 == 0o600 and asked == [key] * 4


async def test_400_days_kept_and_inside_the_history_s_cap(tmp_path, monkeypatch):
    """§19.5 restated: the space's days are kept 400, apart from the 14 days of the 5-minute points, the file a line
    a day; past the cap the 5-minute days go first, the space's never."""
    answers = [{"database": GB + d * MB, "attachments": 2 * GB, "files": 3} for d in range(460)]
    space, history, _ = _reader(tmp_path, monkeypatch, answers)
    for d in range(460):
        await space.read(_Inst(), _at(d, 5))
    found = space.points(_Inst.key)
    assert len(found) == 400 and found[0]["t"] > _at(459, 5) - 400 * DAY and found[-1]["db"] == GB + 459 * MB
    path = history.folder(_Inst.key) / instancespace.FILE
    assert path.read_text().count("\n") <= 400 + 31 and path.stat().st_size < 40_000
    # the 14 days of the 5-minute points pruned, the space kept
    now = _at(459, 6)
    history.add(_Inst.key, [{"t": now - 20 * DAY, "n": 1}, {"t": now, "n": 1}], now)
    assert path.exists() and len(space.points(_Inst.key)) == len(found)
    monkeypatch.setattr(im, "CAP_BYTES", path.stat().st_size + 200)
    history.add(_Inst.key, [{"t": now - DAY + i * 300, "n": 60, "oc": 25.0} for i in range(50)], now)
    assert path.exists() and len(space.points(_Inst.key)) == len(found)


def test_the_space_follows_its_server_like_the_rest(tmp_path):
    """Slice 1's rules: renamed it moves, deleted it goes, a new server of an old name inherits nothing."""
    history = InstanceHistory(tmp_path / "monitor")
    folder = history.folder("old/production")
    folder.mkdir(parents=True)
    (folder / instancespace.FILE).write_text(json.dumps({"t": 1, "d": "2027-03-01", "db": 1, "at": 2, "n": 1}) + "\n")
    history.renamed("old", "new")
    space = instancespace.InstanceSpace(history)
    assert len(space.points("new/production")) == 1 and not space.points("old/production")
    history.renamed("new", None)
    assert not space.points("new/production")


# --- the growth and the forecast ------------------------------------------------------------------------------------

def _points(days: int, db_day: int = 20 * MB, att_day: int = 160 * MB, start: int | None = None, jump=None) -> list:
    start = start if start is not None else _at(0, 5)
    found = []
    for d in range(days):
        found.append({"t": start + d * DAY, "d": f"day{d}", "db": 3 * GB + d * db_day,
                      "at": 8 * GB + d * att_day + (jump(d) if jump else 0), "n": 100 + d})
    return found


def test_the_growth_is_robust_and_needs_3_points():
    """Theil-Sen over the last 30 days: a day of a big import and its cleaning the day after do not bend it; no
    growth under 3 points; «misurato da N giorni» while the days are fewer than 30."""
    # in seconds from the first point, never by the clock: across a change of daylight saving time the 30 days
    # would start an hour apart (31 points in Rome, 30 in UTC: the CI of 2026.1.5535)
    now = _at(0, 5) + 40 * DAY
    steady = instancespace.growth(_points(41), now)
    assert steady["database"] == 20 * MB and steady["attachments"] == 160 * MB and steady["total"] == 180 * MB
    assert steady["points"] == 31 and not steady["short"]
    spike = instancespace.growth(_points(41, jump=lambda d: 5 * GB if d == 30 else 0), now)
    assert abs(spike["attachments"] - 160 * MB) < 10 * MB
    few = instancespace.growth(_points(2, start=_at(39, 5)), now)
    assert few["total"] is None and few["days"] == 2 and few["short"]
    three = instancespace.growth(_points(3, start=_at(38, 5)), now)
    assert three["total"] == 180 * MB and three["days"] == 3 and three["short"]


def test_the_forecast_moves_with_1_gb_of_attachments():
    """The ADR's proof by numbers: 3 days at +10 MB, then a day with 1 GB of attachments more: the growth and the
    day the disk is full move; the free room of the disk divided by what of the instance is on it."""
    now = _at(3, 6)
    calm = _points(3, db_day=0, att_day=10 * MB)
    disk = {"kind": "workspace", "used": 40 * GB, "free": 20 * GB, "total": 60 * GB, "percent": 66.7, "full": None}
    before = instancespace.forecast(instancespace.growth(calm, now), disk, True, now)
    assert before["reason"] is None and before["days"] == 2000 and before["by"] == "instance"
    heavy = calm + [{**calm[-1], "t": calm[-1]["t"] + DAY, "d": "day3", "at": calm[-1]["at"] + GB}]
    grown = instancespace.growth(heavy, now + DAY)
    after = instancespace.forecast(grown, disk, True, now + DAY)
    # 10 MB a day before, 175 MB after (the median of the 6 slopes, 3 of them through the day of 1 GB): ≈ 2000 days
    # become ≈ 114
    assert grown["attachments"] == 175 * MB and after["days"] == 114 and after["full"] != before["full"]
    # the disk's own forecast (all it holds) comes first when sooner
    soon = instancespace.forecast(grown, {**disk, "full": time.strftime("%Y-%m-%d", time.localtime(now + 5 * DAY))},
                                  True, now)
    assert soon["by"] == "disk" and soon["days"] == 5
    assert instancespace.forecast(instancespace.growth(calm[:2], now), disk, True, now)["reason"] == "few"
    assert instancespace.forecast(grown, None, True, now)["reason"] == "no_disk"
    flat = instancespace.growth(_points(5, db_day=0, att_day=0), now + DAY)
    assert instancespace.forecast(flat, disk, True, now)["reason"] == "not_growing"


def test_the_cause_space_over_the_threshold_or_full_within_14_days():
    """UX-018 §3: the disk over the Options' disk warning, or full within 14 days; what grows the most named; a
    database on another machine does not fill this disk; no disk known, no cause."""
    now = _at(10, 6)
    points = _points(11, db_day=200 * MB, att_day=50 * MB)
    disk = {"kind": "workspace", "used": 40 * GB, "free": 2 * GB, "total": 42 * GB, "percent": 95.2, "full": None}
    [cause] = instancespace.space_causes(points, disk, True, 90, now)
    assert cause["over"] and cause["full"] and cause["days"] == 8 and cause["grows"] == "database"
    assert cause["per_day"] == 200 * MB and cause["section"] == "space" and cause["threshold"] == 90
    # the database on another machine: only the attachments fill this disk, 40 days
    [cause] = instancespace.space_causes(points, disk, False, 90, now)
    assert cause["over"] and cause["full"] is None and cause["grows"] == "attachments"
    roomy = {**disk, "used": 10 * GB, "free": 32 * GB, "percent": 23.8}
    assert instancespace.space_causes(points, roomy, True, 90, now) == []
    assert instancespace.space_causes(points, roomy, True, 20, now)[0]["over"]
    assert instancespace.space_causes(points, None, True, 0, now) == []


# --- the alert -------------------------------------------------------------------------------------------------------

async def test_one_alert_for_two_instances_running_out_of_space(tmp_path, monkeypatch):
    """Grouped by cause like slices 2-3: two instances on a disk filling are ONE e-mail; saved at once; not again while
    it lasts nor after a day not read (the points stay); cleared after 3 rounds without; the words in Italian."""
    sent = []

    async def send(options, recipients, subject, text, event=None, language=""):
        sent.append({"to": sorted(recipients), "subject": subject, "text": text, "event": event})
        return []
    monkeypatch.setattr(notify, "send", send)
    mon, settings = _monitor(tmp_path)
    mon.settings, mon.causes = settings, {}
    now = _at(10, 6)
    disk = {"kind": "workspace", "used": 40 * GB, "free": 2 * GB, "total": 42 * GB, "percent": 95.2, "full": None}
    a1 = instancespace.space_causes(_points(11, db_day=200 * MB, att_day=50 * MB), disk, True, 90, now)
    a2 = instancespace.space_causes(_points(11, db_day=0, att_day=50 * MB), disk, True, 90, now)
    await mon.instance_causes({"a1/production": a1, "a2/production": a2})
    assert len(sent) == 1 and "2 instances are running out of space" in sent[0]["subject"]
    lines = sent[0]["text"].splitlines()
    assert lines[1].startswith("a1/production: the disk will be full by ") and "the database grows 200 MB a day" in lines[1]
    assert lines[2] == "a2/production: the disk at 95% (warning at 90%) (new)"
    assert sent[0]["event"]["cause"] == "space"
    assert json.loads((tmp_path / "monitor.json").read_text())["causes"]["space"]
    # the next days: the same cause from the points kept, a day not read included; nothing sent
    for _ in range(4):
        await mon.instance_causes({"a1/production": a1, "a2/production": a2})
    assert len(sent) == 1
    for _ in range(3):
        await mon.instance_causes({"a1/production": [], "a2/production": []})
    assert "space" not in mon.causes
    said = notify.said("it", "\n".join([monitor_module.CAUSE_HEADS["space"], lines[1], lines[2]]))
    assert "il database cresce di 200 MB al giorno (nuova)" in said and "disco occupato 95% (avviso da 90%) (nuova)" in said
    assert "Spazio: il disco che contiene" in said
    assert notify.said("it", "OmniaCLI m: [warning] 2 instances are running out of space") == \
        "OmniaCLI m: [avviso] 2 istanze stanno finendo lo spazio"


async def test_the_round_reads_the_space_when_it_is_due(tmp_path, monkeypatch):
    """One queue (AD-019 §8.1): the space after the log and the mail, and only when its day is due."""
    history = InstanceHistory(tmp_path / "monitor")
    inst = type("I", (), {"key": "acme/production", "plugin": object()})()
    settings = type("S", (), {"servers": {"acme": type("V", (), {"active": True, "instances": {"production": inst}})()}})()
    order = []

    async def told(found, measured):
        order.append("told")
    reader = instancelog.InstanceLog(settings, history, told=told)

    async def read(instance, now=None):
        order.append("log")
        return 0
    monkeypatch.setattr(reader, "read", read)

    class Mail:
        async def read(self, instance, now=None):
            order.append("mail")

    class Space:
        due_now = True

        def due(self, key, now):
            return self.due_now

        async def read(self, instance, now=None):
            order.append("space")
    reader.mail, reader.space = Mail(), Space()
    reader.causes = lambda key, now=None: (order.append("causes"), [])[1]
    await reader.round(_at(0, 6))
    assert order == ["log", "mail", "space", "causes", "told"]
    order.clear()
    reader.space.due_now = False
    await reader.round(_at(0, 7))
    assert order == ["log", "mail", "causes", "told"]


def test_a_compose_project_with_its_database_elsewhere_is_remote():
    inst = type("I", (), {"restart": type("R", (), {"type": "compose"})(),
                          "options": type("O", (), {"db_service": "remote"})()})()
    assert im.where_kind(inst, None) == "remote"
    inst.options.db_service = "machine"
    assert im.where_kind(inst, None) == "cluster"
    inst.options.db_service = "db"
    assert im.where_kind(inst, None) == "service"


# --- the route, REST, MCP and the page --------------------------------------------------------------------------------

def _feed_space(app, key="srv/production", days=12, db_day=200 * MB, att_day=50 * MB):
    now = int(time.time())
    folder = app.state.instance_history.folder(key)
    folder.mkdir(parents=True, exist_ok=True)
    lines = [{"t": now - (days - 1 - d) * DAY, "d": time.strftime("%Y-%m-%d", time.localtime(now - (days - 1 - d) * DAY)),
              "db": 3 * GB + d * db_day, "at": 8 * GB + d * att_day, "n": 1000 + d} for d in range(days)]
    (folder / instancespace.FILE).write_text("".join(json.dumps(p) + "\n" for p in lines))
    (folder / instancespace.STATE).write_text(json.dumps({"at": now - 3600, "state": None}))


def _disk(app, name="acme", free=2 * GB, used=40 * GB):
    today = time.strftime("%Y-%m-%d")
    app.state.disk_history.workspaces[name] = {"points": [[today, used, free, used + free]]}


async def _no_report(monkeypatch):
    from omniacli import pgreport

    async def report(instance):
        return {"long_queries": [], "connections": 3, "max_connections": 100, "cache_hit": 99.6}
    monkeypatch.setattr(pgreport, "report", report)


async def test_the_route_rest_and_mcp_say_the_space(client, monkeypatch):  # noqa: F811
    """The space of the machine's disk of its filestore: the sizes, the growth, the forecast and the cause, the same
    in REST and MCP; the machine's admin reads the disk's mount, a database not known on it is not counted."""
    await _no_report(monkeypatch)
    app = client.app
    _feed(app)
    _feed_space(app)
    inst = app.state.settings.servers["srv"].instances["production"]
    monkeypatch.setattr(type(inst.plugin), "disk_paths", lambda self, instance: [("filestore", "/srv/odoo/data")])
    today = time.strftime("%Y-%m-%d")
    app.state.disk_history.disks["/srv"] = {"device": "/dev/x", "type": "ext4",
                                            "points": [[today, 95 * GB, 3 * GB, 98 * GB]]}
    page = (await client.get("/api/servers/srv/production/monitor", headers={"Authorization": AUTH})).json()
    space = page["space"]
    assert space["database"] == 3 * GB + 11 * 200 * MB and space["attachments"] == 8 * GB + 11 * 50 * MB
    assert space["growth"]["database"] == 200 * MB and space["growth"]["total"] == 250 * MB
    assert space["disk"]["kind"] == "machine" and space["disk"]["mount"] == "/srv" and not space["database_here"]
    assert space["forecast"]["days"] == 60 and space["disk"]["threshold"] == 90 and len(space["points"]) == 12
    [cause] = [c for c in page["verdict"]["causes"] if c["kind"] == "space"]
    assert cause["over"] and cause["section"] == "space" and cause["full"] is None
    rest = (await client.get("/api/v1/instances/srv/production/monitor",
                             headers={"Authorization": "Bearer mcp-test-token"})).json()
    tool = await call(client, "instance_monitor", server_name="srv", role="production")
    for found in (rest, tool):
        assert found["space"]["growth"] == space["growth"] and any(c["kind"] == "space" for c in found["verdict"]["causes"])


async def test_a_workspaces_people_read_no_path_host_or_other_database(workspaces, client, monkeypatch):  # noqa: F811
    """AD-019 §8.5 for the space: the workspace's admin reads its own disk (no mount, no path, no other workspace's
    disk), its user only the cause without a remedy or the section."""
    await _no_report(monkeypatch)
    app = client.app
    _feed(app)
    _feed_space(app)
    _disk(app, "acme", free=2 * GB)
    _disk(app, "beta", free=777 * GB, used=1 * GB)  # another workspace's disk: never read for acme
    app.state.disk_history.disks["/var/lib/omniacli-storage"] = {"points": [[time.strftime("%Y-%m-%d"), 1, 1, 2]]}
    for who in (None, "mario", "luca"):
        headers = {"Authorization": AUTH} if who is None else post_as(who)
        resp = await client.get("/api/servers/srv/production/monitor", headers=headers)
        assert resp.status_code == 200, who
        data = resp.json()
        assert any(c["kind"] == "space" for c in data["verdict"]["causes"]), who
        assert ("space" in data) is (who != "luca")
        if who is not None:
            for word in ("lab3", "lab4", "/var/", "/srv/", "mount", str(777 * GB), "beta"):
                assert word not in resp.text, (who, word)
        if "space" in data:
            assert data["space"]["disk"]["kind"] == "workspace" and data["space"]["disk"]["free"] == 2 * GB
            # a venv of the workspace: which disk holds its database is not known, its growth not counted
            assert data["space"]["database_here"] is False and data["space"]["where"] == "cluster"


async def test_the_space_on_the_page(workspaces, client):  # noqa: F811
    """UX-018 §5: Spazio closed, after Database and before Posta, its line, one chart with its label, for the machine's
    admin and the workspace's admin, never for its user; no primary; titles other than the text; no dialog; tokens."""
    for who in ("admin", "mario", "luca"):
        page = (await client.get("/servers/srv", headers=post_as(who) if who != "admin" else {"Authorization": AUTH})).text
        panel = page[page.index('<section class="tab-panel panel mon" data-panel="monitor"'):]
        panel = panel[:panel.index("<style>")]
        assert ('data-mon="space"' in panel) == (who != "luca"), who
        if who == "luca":
            continue
        fold = panel[panel.index('data-mon="space"'):]
        fold = fold[:fold.index("</details>")]
        assert 'data-mon-chart="space"' in fold and 'role="img"' in fold and "aria-label" in fold
        assert panel.index('data-mon="space"') < panel.index('data-mon="mail"')
        assert "<details open" not in panel and 'class="primary' not in panel
        for match in re.finditer(r'<(button|summary)\b([^>]*)>(.*?)</\1>', fold, flags=re.S):
            title = re.search(r'title="([^"]*)"', match.group(2))
            text = re.sub(r"<[^>]+>", "", match.group(3)).strip()
            assert title and title.group(1) and title.group(1) != text, match.group(0)[:120]
    template = (Path(im.__file__).parent / "templates" / "server.html").read_text(encoding="utf-8")
    script = template[template.index("// Space: the database"):template.index("async function load()")]
    for word in ("alert(", "confirm(", "prompt(", "#fff", "rgb(", "#000"):
        assert word not in script
    assert "drawSpace(data);" in template and "space: M.openSpace" in template and "M.spaceRemedy[who]" in template
    it = json.loads((Path(im.__file__).parent / "i18n" / "it" / "server.json").read_text(encoding="utf-8"))
    assert it["Database {database} · attachments {attachments} · {growth} a day"] == \
        "Database {database} · allegati {attachments} · {growth} al giorno"
    assert it["The disk will be full by {date}: the database grows {size} a day."] == \
        "Il disco sarà pieno il giorno {date}: il database cresce di {size} al giorno."
    assert it["Space taken"] == "Spazio occupato" and it["Attachments and files"] == "Allegati e file"
    for name in ("server.json", "alerts.json"):
        path = Path(im.__file__).parent / "i18n" / "it" / name
        text = path.read_text(encoding="utf-8")
        assert text == json.dumps(json.loads(text), ensure_ascii=False, indent=1, sort_keys=True) + "\n", name


# --- after the review of 98f1c65 --------------------------------------------------------------------------------------

def _history(disks=None, workspaces=None):
    return type("H", (), {"disks": disks or {}, "workspaces": workspaces or {}})()


def _compose(folder, db_service="db", paths=()):
    plugin = type("P", (), {"disk_paths": lambda self, instance: list(paths)})()
    return type("I", (), {"plugin": plugin, "restart": type("R", (), {"type": "compose", "service": folder})(),
                          "options": type("O", (), {"db_service": db_service})()})()


def test_a_compose_instance_outside_a_workspace_has_the_machine_disk_of_its_project():
    """A compose project of the machine (no workspace): its plugin names no path, its project's folder holds its
    volumes, its own database service too: the machine's disk of that folder, with the cause when it fills."""
    today = time.strftime("%Y-%m-%d")
    history = _history(disks={"/": {"points": [[today, 10 * GB, 90 * GB, 100 * GB]]},
                              "/srv": {"points": [[today, 99 * GB, 1 * GB, 100 * GB]]}})
    disk, here = instancespace.instance_disk(_compose("/srv/omniacli/shop/production"), None, history, "service")
    assert disk["kind"] == "machine" and disk["mount"] == "/srv" and disk["percent"] == 99.0 and here
    assert instancespace.space_causes([], disk, here, 90, time.time())[0]["over"]
    hidden, _ = instancespace.instance_disk(_compose("/srv/omniacli/shop/production"), None, history, "service",
                                            customer=True)
    assert "mount" not in hidden
    # in the machine's cluster or on another machine: its database is not on that disk
    assert instancespace.instance_disk(_compose("/srv/x", "machine"), None, history, "cluster")[1] is False
    assert instancespace.instance_disk(_compose("/srv/x", "remote"), None, history, "remote")[1] is False
    # a plugin's own path wins (Odoo's filestore)
    disk, _ = instancespace.instance_disk(_compose("/srv/x", paths=[("filestore", "/opt/data")]), None, history,
                                          "service")
    assert disk["mount"] == "/"


def test_a_disk_record_older_than_2_days_is_stale_and_says_its_day():
    """A disks' history that stopped recording: its percent, its free room and a «full by» day already past are not
    told as now; no cause from it; the page says the day of its last record."""
    now = time.time()
    old = time.strftime("%Y-%m-%d", time.localtime(now - 5 * DAY))
    history = _history(workspaces={"acme": {"points": [[old, 99 * GB, 1 * GB, 100 * GB]]}})
    disk, here = instancespace.instance_disk(_compose("/w/acme/odoo"), "acme", history, "service", now=now)
    assert disk == {"kind": "workspace", "day": old, "stale": True} and here
    points = _points(10, start=int(now) - 9 * DAY)
    assert instancespace.space_causes(points, disk, here, 90, now) == []
    view = instancespace.space_view(points, {"at": now, "state": None}, disk, here, "service", 90, now)
    assert view["forecast"]["reason"] == "stale" and view["disk"]["day"] == old and "free" not in view["disk"]
    yesterday = time.strftime("%Y-%m-%d", time.localtime(now - DAY))
    history.workspaces["acme"]["points"].append([yesterday, 99 * GB, 1 * GB, 100 * GB])
    disk, _ = instancespace.instance_disk(_compose("/w/acme/odoo"), "acme", history, "service", now=now)
    assert disk["stale"] is False and disk["percent"] == 99.0
    template = (Path(im.__file__).parent / "templates" / "server.html").read_text(encoding="utf-8")
    assert "spaceWhy: {stale:" in template and "disk && !disk.stale" in template


# the Italian of the space's words with a number in them (the page's and the e-mails')
SPACE_IT = {
    "server.json": ("The disk will be full by {date}: the database grows {size} a day.",
                    "The disk will be full by {date}: the attachments grow {size} a day.",
                    "The disk will be full by {date} at the pace of the last days, with all it holds.",
                    "Disk at {percent}%: above {threshold}% it is to look at.", "Disk at {percent}%.",
                    "The disk of the workspace: {free} free of {total} ({percent}% taken; above {threshold}% it is to look at).",
                    "The disk of the machine{mount}: {free} free of {total} ({percent}% taken; above {threshold}% it is to look at).",
                    "At this pace it is full by {date}, in {days} days.",
                    "At the pace of the last days of all it holds, it is full by {date}, in {days} days.",
                    "Measured for {days} days: the forecast needs 3 points, one a day.",
                    "Growth measured for {days} days.",
                    "Space taken by {key}: database {database}, attachments {attachments} on {date}",
                    "It grows {total} a day: the database {database}, the attachments {attachments} ({files} files).",
                    "Database {database} · attachments {attachments} · {growth} a day"),
    "alerts.json": tuple(line + mark for line in ("{key}: the disk at {percent}% (warning at {threshold}%)",
                                                  "{key}: the disk will be full by {date}: the database grows {size} MB a day",
                                                  "{key}: the disk will be full by {date}: the attachments grow {size} MB a day",
                                                  "{key}: the disk will be full by {date} at the pace of the last days")
                         for mark in ("", " (new)")),
}


def test_the_italian_words_of_the_space_need_no_article_before_a_number():
    """«oltre il 1%», «al 8%», «verso il 11/05» are wrong Italian: no article right before a number of the space's
    words, in the page and in the e-mails; «fra 1 giorni» neither."""
    article = re.compile(r"\b(il|al|dal|del|nel|sul|lo|gli|i|la|le)\s+\{(percent|threshold|date|day|days|size|n|total|free)\}")
    for name, keys in SPACE_IT.items():
        found = json.loads((Path(im.__file__).parent / "i18n" / "it" / name).read_text(encoding="utf-8"))
        for key in keys:
            assert not article.search(found[key]), (key, found[key])
            assert "{days} giorni" not in found[key], found[key]
    said = notify.said("it", monitor_module.SPACE_LINES["over"].format(key="a/production", percent=8, threshold=1))
    assert said == "a/production: disco occupato 8% (avviso da 1%)"


async def test_a_growth_under_1_mb_a_day_is_not_0(tmp_path, monkeypatch):
    """The e-mail's growth with one decimal under 10 MB (400 kB a day is 0,4 MB, never 0); the page's in kB under
    1 MB."""
    sent = []

    async def send(options, recipients, subject, text, event=None, language=""):
        sent.append(text)
        return []
    monkeypatch.setattr(notify, "send", send)
    mon, settings = _monitor(tmp_path)
    mon.settings, mon.causes = settings, {}
    now = _at(10, 6)
    disk = {"kind": "workspace", "used": 40 * GB, "free": 3 * MB, "total": 40 * GB, "percent": 99.9, "full": None}
    causes = instancespace.space_causes(_points(11, db_day=0, att_day=400_000), disk, True, 99.95, now)
    assert causes[0]["full"] and causes[0]["per_day"] == 400_000
    await mon.instance_causes({"a1/production": causes})
    assert "the attachments grow 0.4 MB a day" in sent[0]
    assert "gli allegati crescono di 0,4 MB al giorno" in notify.said("it", sent[0].splitlines()[1])
    assert monitor_module._megabytes(180_400_000) == 180
    template = (Path(im.__file__).parent / "templates" / "server.html").read_text(encoding="utf-8")
    assert "`${num(b / 1e3, 0)} kB`" in template
