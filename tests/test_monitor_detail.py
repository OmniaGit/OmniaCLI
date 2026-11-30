# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The detail of a row of «Le 10 pagine più lente» and Odoo's profiler driven from it (AD-019, «Dettaglio di una
pagina e profilazione»; Carlo, 30/11/2026): what each hour keeps of a page within the history's cap, the detail read
from it, the routes of the page, the REST API and MCP, the profiler for the machine's admins only, its fixed
statements, and the page."""

import json
import re
import time
from pathlib import Path

import pytest

from omniacli import composehelper, instanceprofile, monitordetail, odoolog, ops
from omniacli import instancemonitor as im
from omniacli.instancemonitor import InstanceHistory

from .test_api_handover_move import tokens
from .test_app import AUTH, client  # noqa: F401 - the client fixture
from .test_instance_log import _points
from .test_instance_monitor import _feed
from .test_mcp import HEADERS, call, rpc
from .test_workspaces import post_as, workspaces  # noqa: F401 - the workspaces fixture

NOW = 1_800_000_000  # a multiple of 3600
HOUR = NOW - 3600


REAL_CAPTURE = ops.capture


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    """This module's tests keep instanceprofile._run (conftest leaves it): ops.capture never runs the helper nor psql
    here (git and the rest of the pages' commands run as in the other tests)."""
    async def refused(cmd, *a, **k):
        if any(word in str(c) for c in cmd for word in ("pg-profil", "psql", "compose-helper", "sudo")):
            raise AssertionError(f"a command of the database ran in the tests: {cmd[:3]}")
        return await REAL_CAPTURE(cmd, *a, **k)
    monkeypatch.setattr(ops, "capture", refused)


def _line(when: int, target: str, seconds: float, sql: float = 0.01, queries: int = 4, status: int = 200) -> str:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(when))
    rest = seconds - sql
    return (f"{stamp},123 7 INFO acme werkzeug: 10.0.0.9 - - [x] \"POST {target} HTTP/1.1\" {status} - "
            f"{queries} {sql:.3f} {rest:.3f}")


def test_each_hour_keeps_the_detail_of_its_pages():
    """A page of an hour keeps its 12 classes, its slowest calls (second of the hour, ms, ms in SQL, queries) and the
    split by #model.method that Odoo 19 writes, only where the path does not say it already."""
    counter = odoolog.Counter()
    for i in range(12):
        counter.line(_line(HOUR + 60 * i, "/web/dataset/call_button#sale.order.action_confirm", 0.2 + i, 0.1, 30 + i))
    counter.line(_line(HOUR + 5, "/xmlrpc/2/object#res.partner.read", 0.05))
    counter.line(_line(HOUR + 6, "/web/dataset/call_kw/res.partner/web_read#res.partner.web_read", 0.05))
    counter.line(_line(HOUR + 7, "/web/dataset/call_kw/res.partner/web_read#res.partner.unlink'--", 0.05))
    pages = counter.hours[HOUR]
    button = odoolog.page_of(pages["/web/dataset/call_button"])
    assert button[0] == 12 and sum(button[3]) == 12 and len(button[4]) == 4 * odoolog.CALLS_OPEN
    assert button[4][:4] == [660, 11200, 100, 41]  # the slowest first: 11.2 s at 11 minutes, 41 queries
    assert button[5] == {"sale.order.action_confirm": [12, button[1], 11200]} and 68_300 < button[1] <= 68_400
    assert odoolog.page_of(pages["/xmlrpc/<n>/object"])[5] == {"res.partner.read": [1, 50, 50]}
    # the path says it already; a fragment that is no name of the code is never kept
    assert odoolog.page_of(pages["/web/dataset/call_kw/res.partner/web_read"])[5] == {}
    # written: the 10 slowest pages keep 10 calls, the others none; the classes without their zeros at the end
    many = {f"/p{i}": [3, 3000 * (60 - i), 1000 * (60 - i), [0, 0, 0, 0, 0, 0, 0, 3], [1, 1000 * (60 - i), 5, 2] * 10]
            for i in range(60)}
    kept = odoolog.kept(many)
    assert len(kept) == odoolog.PAGES_KEPT
    assert [len(v[4]) // 4 for v in kept.values()] == [10] * odoolog.CALLS_FULL + [0] * (odoolog.PAGES_KEPT - 10)
    assert kept["/p0"][3] == [0, 0, 0, 0, 0, 0, 0, 3] and len(kept["/p0"]) == 5


def test_a_record_of_before_reads_as_one_without_its_detail(tmp_path):
    """The pages of the hours written before this slice have three numbers: the table and the detail read them."""
    old = [{"t": HOUR, "y": "pages", "p": {"/my/orders/<n>": [10, 20000, 4000]}}]
    [row] = im.slowest(old, {}, NOW - 86400)
    assert row == {"path": "/my/orders/<n>", "count": 10, "mean": 2.0, "max": 4.0}
    found = monitordetail.page_detail(old, {}, "/my/orders/<n>", "24h", NOW)
    assert found["count"] == 10 and found["calls"] == [] and found["methods"] == [] and found["median"] is None


def test_an_address_of_another_program_stays_said_not_of_odoo():
    """Carlo, 30/11/2026: the .php scanned by bots stay in the table, the server spent the time; said «non di Odoo»."""
    pages = [{"t": HOUR, "y": "pages", "p": {"/wp-login.php": [40, 400000, 30000], "/web/login": [5, 500, 200],
                                             "/vendor/phpunit/src/eval-stdin.php/x": [2, 100, 60]}}]
    rows = {r["path"]: r for r in im.slowest(pages, {}, NOW - 86400)}
    assert rows["/wp-login.php"]["not_odoo"] is True and rows["/vendor/phpunit/src/eval-stdin.php/x"]["not_odoo"]
    assert "not_odoo" not in rows["/web/login"]
    assert odoolog.not_odoo("/xmlrpc.php") and not odoolog.not_odoo("/web/phpinfo")


def test_the_detail_of_a_page_over_a_period():
    """Calls hour by hour (not kept: None, an hour with fewer pages than kept: 0), the classes summed, the 10 slowest
    calls of every hour with their time, the split by model.method; never a 0 for an hour not read."""
    path = "/web/dataset/call_button"
    full = {f"/other/{i}": [1, 1, 1] for i in range(odoolog.PAGES_KEPT)}  # an hour whose 50 pages are others
    counter = odoolog.Counter()
    for i in range(15):
        counter.line(_line(HOUR - 7200 + 100 + i, f"{path}#sale.order.action_confirm", 1.5 + i / 10, 0.4, 20))
    counter.line(_line(HOUR - 7200 + 200, f"{path}#account.move.action_post", 4.0, 1.0, 90))
    records = [{"t": HOUR - 7200, "y": "pages", "p": odoolog.kept(counter.hours[HOUR - 7200])},
               {"t": HOUR - 3600 * 5, "y": "pages", "p": full},
               {"t": HOUR - 3600 * 6, "y": "pages", "p": {"/web/login": [1, 10, 10]}}]
    open_hours = {str(HOUR): {path: [2, 600, 400, [0, 0, 1, 1], [10, 400, 50, 3, 20, 200, 20, 2]]}}
    found = monitordetail.page_detail(records, open_hours, path, "24h", NOW - 1)
    assert found["count"] == 18 and found["max"] == 4.0
    by = {h["t"]: h["count"] for h in found["hours"]}
    assert by[HOUR - 7200] == 16 and by[HOUR] == 2 and by[HOUR - 3600 * 5] is None and by[HOUR - 3600 * 6] == 0
    assert by[HOUR - 3600 * 3] is None  # no record: the log was not read then
    assert found["not_kept"] == 1 and sum(found["classes"]) == 18 and len(found["classes"]) == odoolog.CLASSES
    calls = found["calls"]
    assert len(calls) == monitordetail.SLOWEST_CALLS and calls[0] == {"t": HOUR - 7200 + 200, "seconds": 4.0,
                                                                         "sql": 1.0, "queries": 90}
    assert [c["seconds"] for c in calls] == sorted((c["seconds"] for c in calls), reverse=True)
    assert [m["name"] for m in found["methods"]] == ["sale.order.action_confirm", "account.move.action_post"]
    assert found["methods"][1] == {"name": "account.move.action_post", "count": 1, "mean": 4.0, "max": 4.0}
    assert 1.5 <= found["median"] <= 3.0 and 3.0 <= found["p95"] <= found["max"]
    # read in the classes, «1 in 20 over» never passes the slowest call (lab3: 4.11 s with the slowest at 3.48 s)
    one = monitordetail.page_detail([{"t": HOUR, "y": "pages", "p": {path: [20, 69600, 3480, [0] * 9 + [20], []]}}], {},
                                    path, "24h", NOW)
    assert one["p95"] == one["median"] == 3.48
    with pytest.raises(ValueError):
        monitordetail.page_detail(records, {}, path, "2d", NOW)
    assert monitordetail.valid_path("/my/orders/<n>") and not monitordetail.valid_path("/x?a=1")
    assert not monitordetail.valid_path("relative") and not monitordetail.valid_path("/" + "a" * 200)


SPACE_MOST = 30 * 1024  # the space's daily points kept in the instance's folder (slice 4: 400 days, inside the cap)


def worst_day() -> int:
    """The bytes of a day of an instance's history at its real maximum: 288 load points, two log records a read, 288
    mail records, 24 hours of 50 pages of PATH_MOST characters with every number at its widest, the 10 slowest with
    their 10 calls and METHODS_KEPT names of METHOD_MOST characters."""
    point = json.dumps({"t": NOW, "n": 60, "oc": 25.5, "ocx": 40.1, "om": 410.2, "omx": 450.3, "dc": 3.1, "dcx": 9.2,
                        "dm": 120.4, "dmx": 130.5, "w": 3, "ck": 5, "up": 5}, separators=(",", ":"))
    span = json.dumps({**_points(1200, slow3=30, failed=4), "e": 2, "w": 14, "a": 30, "ln": 1500}, separators=(",", ":"))
    mail = json.dumps({"t": NOW, "y": "mail", "mr": 99999, "mx": 99999,
                       "mc": {c: 99999 for c in composehelper.MAIL_CLASSES}}, separators=(",", ":"))
    many = {}
    for i in range(odoolog.PAGES_KEPT):
        entry = odoolog.new_page()
        entry[0:3] = [99_999, 999_999_999, 999_999]
        entry[3] = [99_999] * odoolog.CLASSES
        entry[4] = [v for c in range(odoolog.CALLS_OPEN) for v in (3599, 999_999 - c, 999_999, 99_999)]
        entry[5] = {("m" * odoolog.METHOD_MOST + f".x{k}")[-odoolog.METHOD_MOST:]: [99_999, 999_999_999, 999_999]
                    for k in range(odoolog.METHODS_KEPT)}
        many[("/" + f"{i:03d}" + "a" * 200)[:odoolog.PATH_MOST]] = entry
    pages = json.dumps({"t": NOW, "y": "pages", "p": odoolog.kept(many)}, separators=(",", ":"))
    return 288 * (len(point) + 1) + 288 * 2 * (len(span) + 1) + 288 * (len(mail) + 1) + 24 * (len(pages) + 1)


def test_the_history_with_the_detail_stays_under_its_cap():
    """AD-019 19.5 re-stated with the detail and the space: 14 days of the real maximum, and the space's points, stay
    under the cap, so the 7 and 14 days never shrink by themselves (the review of 30/11: 5 methods of 100 characters
    on every page made 12.6 MB)."""
    kept = odoolog.kept({f"/p{i}": [1, 1000 * (60 - i), 1, [1], [1, 1, 1, 1] * 10, {"a.b": [1, 1, 1]}] for i in range(60)})
    assert [len(v) for v in kept.values()] == [6] * odoolog.CALLS_FULL + [5] * (odoolog.PAGES_KEPT - odoolog.CALLS_FULL)
    assert all(v[4] == [] for v in list(kept.values())[odoolog.CALLS_FULL:])
    total = 14 * worst_day() + SPACE_MOST
    assert total < im.CAP_BYTES, total


async def test_the_route_rest_and_mcp_of_a_pages_detail(workspaces, client):  # noqa: F811
    """One function for the page, the REST API and MCP; who reads the table reads the detail (the machine's admin,
    the workspace's admin, a developer's token), its user never."""
    app = client.app
    _feed(app)
    hour = int(time.time()) // 3600 * 3600 - 3600
    app.state.instance_history.add("srv/production", [{"t": hour, "y": "pages", "p": {
        "/web/dataset/call_button": [3, 9000, 5000, [0, 0, 0, 0, 0, 0, 1, 0, 1, 0, 1],
                                     [100, 5000, 2000, 40, 200, 2500, 10, 9, 300, 1500, 1, 2],
                                     {"sale.order.action_confirm": [3, 9000, 5000]}]}}])
    url = "/api/servers/srv/production/monitor/page?path=/web/dataset/call_button"
    page = (await client.get(url, headers={"Authorization": AUTH})).json()
    assert page["count"] == 3 and page["calls"][0] == {"t": hour + 100, "seconds": 5.0, "sql": 2.0, "queries": 40}
    assert page["methods"] == [{"name": "sale.order.action_confirm", "count": 3, "mean": 3.0, "max": 5.0}]
    assert (await client.get(url, headers=post_as("mario"))).json()["count"] == 3
    assert (await client.get(url, headers=post_as("luca"))).status_code == 403
    assert (await client.get(url, headers=post_as("eva"))).status_code == 403
    bad = await client.get("/api/servers/srv/production/monitor/page?path=/x%3Fa%3D1", headers={"Authorization": AUTH})
    assert bad.status_code == 400
    found = await tokens(client)
    rest = await client.get("/api/v1/instances/srv/production/monitor/page",
                            params={"path": "/web/dataset/call_button", "period": "7d"}, headers=found["developer"])
    assert rest.status_code == 200 and rest.json()["count"] == 3 and rest.json()["period"] == "7d"
    assert (await client.get("/api/v1/instances/srv/production/monitor/page", params={"path": "/web/dataset/call_button"},
                             headers=found["workspace"])).status_code == 200
    tool = await call(client, "instance_monitor_page", server_name="srv", role="production",
                      path="/web/dataset/call_button")
    assert tool["count"] == 3 and set(tool) == set(page)


class _Fake:
    """The database of an Odoo 18 seen through the helper: the window's parameter, the profiles, the signal."""

    def __init__(self):
        self.until, self.calls, self.signals = None, [], 0
        now = int(time.time())
        self.profiles = [[3, now - 60, "/web/dataset/call_button?", 2.5, 40],
                         [2, now - 120, "/my/orders/22?access_token=abc", 0.4, 3],
                         [1, now - 180, "/web/dataset/call_button/sale.order/action_confirm?", 1.0, 9]]

    async def capture(self, cmd, env=None, timeout=None, **kw):
        if not any(a in cmd for a in ("pg-profiles", "pg-profiling")):
            return await REAL_CAPTURE(cmd, env=env, timeout=timeout, **kw)
        self.calls.append(list(map(str, cmd)))
        action = next(a for a in ("pg-profiles", "pg-profiling") if a in cmd)
        args = cmd[cmd.index(action) + 1:]
        if action == "pg-profiling":
            before = self.until
            self.signals += 1
            self.until = None if args[2] == "-" else args[2].replace("T", " ")
            return 0, json.dumps({"before": before, "until": self.until})
        if len(args) == 3:
            return 0, json.dumps({"queries": [[int(i), 812.5, "SELECT \"sale_order\".\"id\" FROM \"sale_order\" WHERE"]
                                              for i in args[2].split(",")]})
        return 0, json.dumps({"version": "18.0.1.3", "until": self.until,
                              "now": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()), "profiles": self.profiles})


def _compose(app):
    """srv/production as a compose project, so the helper's command is the one asked."""
    from omniacli.config import parse_servers
    data = {"type": "docker", "production": {"restart": {"type": "compose", "service": "/srv/acme-odoo"},
                                             "repositories": [], "database": "main"}}
    inst = parse_servers({"srv": data})["srv"].production
    app.state.settings.servers["srv"].instances["production"] = inst
    return inst


async def test_the_profiler_is_the_machine_admins_only(workspaces, client, monkeypatch, env):  # noqa: F811
    """Open for 15 minutes (the only write, through the helper's fixed statement), the profiles of the page listed with
    their slowest queries and the address of Odoo's view, closed back to how it was; each action in the access log
    with who and until when. A workspace's admin and its tokens never reach it, in the JSON as in the page."""
    app = client.app
    _compose(app)
    fake = _Fake()
    monkeypatch.setattr(ops, "capture", fake.capture)
    base = "/api/servers/srv/production/profiling"
    admin = {"Authorization": AUTH, "Origin": "http://omniacli.test"}
    state = (await client.get(f"{base}?path=/web/dataset/call_button", headers=admin)).json()
    assert state["open"] is False and state["source"] is None and state["speedscope_open_only"] is True
    # the profiles of that page only (the normalised path of their URL), the newest first, with their queries
    assert [p["id"] for p in state["profiles"]] == [3]
    first = state["profiles"][0]
    # Odoo's own view at the instance's address; this one has none: its path only, never the panel's address
    assert first["slowest"][0]["ms"] == 812.5 and first["speedscope_path"] == "/web/speedscope/3"
    assert first["speedscope"] is None
    assert ["pg-profiles", "db", "main", "3"] == fake.calls[-1][-4:]
    for minutes in (10, "15", None):
        assert (await client.post(f"{base}/open", json={"minutes": minutes}, headers=admin)).status_code == 400
    assert not [c for c in fake.calls if "pg-profiling" in c]
    opened = (await client.post(f"{base}/open", json={"minutes": 15, "path": "/web/dataset/call_button"},
                                headers=admin)).json()
    assert opened["ok"] and abs(opened["until"] - (time.time() + 900)) < 5
    write = next(c for c in fake.calls if "pg-profiling" in c)
    assert write[-4:-1] == ["pg-profiling", "db", "main"] and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", write[-1])
    state = (await client.get(base, headers=admin)).json()
    assert state["open"] is True and state["opened"]["by"] == "admin" and state["opened"]["minutes"] == 15
    kept = json.loads((app.state.instance_history.folder("srv/production") / instanceprofile.FILE).read_text())
    assert kept["before"] is None and oct((app.state.instance_history.folder("srv/production")
                                           / instanceprofile.FILE).stat().st_mode & 0o777) == "0o600"
    closed = (await client.post(f"{base}/close", headers=admin)).json()
    assert closed == {"ok": True, "until": None, "removed": True} and fake.until is None and fake.signals == 2
    text = json.dumps(app.state.access_log.recent())
    assert re.search(r"Odoo's profiling of srv/production opened until \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC \(15 minutes\)",
                     text) and "Odoo's profiling of srv/production closed" in text
    # the workspace's admin: refused, its page without a word of it
    for method, path in (("GET", base), ("POST", f"{base}/open"), ("POST", f"{base}/close")):
        resp = await client.request(method, path, headers=post_as("mario"), json={"minutes": 15})
        assert resp.status_code == 403, (method, path)
    page = (await client.get("/servers/srv", headers=post_as("mario"))).text
    for word in ("data-profiling", "data-mon-prof", "rofil", "speedscope"):
        assert word not in page, word
    assert "data-mon-page" in page and "mon-page-link" in page
    mine = (await client.get("/servers/srv", headers={"Authorization": AUTH})).text
    assert 'data-profiling="/api/servers/srv/production/profiling"' in mine and "data-mon-prof-open" in mine
    # REST and MCP: the machine's admin token; never a workspace's, a developer's or a CI's
    found = await tokens(client)
    rest = await client.get("/api/v1/instances/srv/production/profiling", params={"path": "/web/dataset/call_button"},
                            headers=found["admin"])
    assert rest.status_code == 200 and [p["id"] for p in rest.json()["profiles"]] == [3]
    for who in ("workspace", "developer", "ci"):
        for method, path, body in (("GET", "/api/v1/instances/srv/production/profiling", None),
                                   ("POST", "/api/v1/instances/srv/production/profiling/open", {"minutes": 15}),
                                   ("POST", "/api/v1/instances/srv/production/profiling/close", None)):
            resp = await client.request(method, path, headers=found[who], json=body)
            assert resp.status_code == 403, (who, method, path, resp.text)
            assert "profiles" not in resp.text
    opened = await client.post("/api/v1/instances/srv/production/profiling/open", json={"minutes": 30},
                               headers=found["admin"])
    assert opened.status_code == 200 and abs(opened.json()["until"] - (time.time() + 1800)) < 5
    admin_mcp = {**HEADERS, **found["admin"]}
    tool = await call(client, "profiling_status", headers=admin_mcp, server_name="srv", role="production",
                      path="/web/dataset/call_button")
    assert tool["open"] is True and [p["id"] for p in tool["profiles"]] == [3]
    assert (await call(client, "profiling_close", headers=admin_mcp, server_name="srv", role="production"))["ok"]
    listed = {t["name"] for t in (await rpc(client, "tools/list", headers={**HEADERS, **found["workspace"]})
                                  ).json()["result"]["tools"]}
    assert not {"profiling_status", "profiling_open", "profiling_close"} & listed
    refused = await call(client, "profiling_status", headers={**HEADERS, **found["workspace"]}, server_name="srv",
                         role="production")
    assert "error" in refused and "profiles" not in json.dumps(refused)


async def test_closing_puts_the_window_back_as_it_was(tmp_path, monkeypatch):
    """Opened while Odoo had a window of its own that had ended: closed, that value comes back; opened again while
    open, the value of before stays the first one; a window open before the opening ends now."""
    history = InstanceHistory(tmp_path / "monitor")
    profiling = instanceprofile.Profiling(history)
    written = []
    values = {"v": "2026-01-01 00:00:00"}

    async def run(instance, action, argument, query):
        if action == "pg-profiles":
            return {"version": "17.0.1.3", "until": values["v"], "now": "2026-11-30 10:00:00", "profiles": []}
        written.append(argument)
        before, values["v"] = values["v"], None if argument == "-" else argument.replace("T", " ")
        return {"before": before, "until": values["v"]}
    monkeypatch.setattr(instanceprofile, "_run", run)

    class Inst:
        key = "acme/production"
    now = instanceprofile.utc_time("2026-11-30 10:00:00")
    await profiling.open(Inst, 15, "carlo", now=now)
    await profiling.open(Inst, 30, "carlo", now=now + 60)
    assert profiling.load(Inst.key)["before"] == "2026-01-01 00:00:00"
    await profiling.close(Inst, "carlo", now=now + 120)
    assert written == ["2026-11-30T10:15:00", "2026-11-30T10:31:00", "2026-01-01T00:00:00"]
    # Odoo's own window, open until 11:00: closed from here, it ends now
    values["v"] = "2026-11-30 11:00:00"
    profiling.save(Inst.key, {})
    await profiling.close(Inst, "carlo", now=now + 180)
    assert written[-1] == "2026-11-30T10:03:00"
    # open over a window still open in Odoo: closed, it ends now (never back to an end later than now)
    values["v"] = "2026-11-30 11:00:00"
    await profiling.open(Inst, 15, "carlo", now=now + 240)
    await profiling.close(Inst, "carlo", now=now + 300)
    assert written[-1] == "2026-11-30T10:05:00"


async def test_an_odoo_before_15_has_no_profiler_and_nothing_is_written(monkeypatch):
    calls = []

    async def capture(cmd, env=None, timeout=None, **kw):
        calls.append(cmd)
        return 1, 'ERROR:  relation "ir_profile" does not exist\nLINE 1: ...'
    monkeypatch.setattr(ops, "capture", capture)

    class Inst:
        key = "acme/production"

        class restart:
            type = "compose"

            @staticmethod
            def command(*args):
                return ["sudo", "helper", *args]

        class options:
            db_service, database = "db", "main"
    with pytest.raises(instanceprofile.NoProfiler):
        await instanceprofile.Profiling(InstanceHistory(Path("/nonexistent"))).open(Inst, 15, "carlo")
    assert len(calls) == 1 and "pg-profiles" in calls[0]


def test_the_helper_takes_fixed_statements_with_a_time_or_ids(tmp_path, monkeypatch):
    """pg-profiles and pg-profiling run the fixed statements, their arguments numbers or a time, never the caller's
    text; the reads READ ONLY with their JSON last (psql 12 to 14 print only the last result), the write one
    transaction with Odoo's signal for 16 to 19; the SQL of a profile without its parameters, cut at 300."""
    monkeypatch.setattr(composehelper, "services", lambda project: ["odoo", "db"])
    monkeypatch.setattr(composehelper, "psql_options", lambda project, name: ("--user", "postgres"))
    [cmd] = composehelper.commands(tmp_path, "pg-profiles", ["db", "main"])
    assert cmd[:5] == ["exec", "-T", "--user", "postgres", "db"] and cmd[-2:] == ["main", composehelper.PROFILES_QUERY]
    [cmd] = composehelper.commands(tmp_path, "pg-profiles", ["db", "main", "3,4"])
    assert cmd[-1] == composehelper.PROFILE_SQL_QUERY.format(ids="3,4")
    [cmd] = composehelper.commands(tmp_path, "pg-profiling", ["db", "main", "2026-11-30T10:15:00"])
    assert "'2026-11-30 10:15:00'" in cmd[-1] and cmd[cmd.index("-c") + 1] == composehelper.SCRIPTS["pg-profiling"]
    [cmd] = composehelper.commands(tmp_path, "pg-profiling", ["db", "main", "-"])
    assert cmd[-1] == composehelper.PROFILING_DELETE
    for action, bad in (("pg-profiles", ["db", "main", "1;DROP"]), ("pg-profiles", ["db", "main", ",".join("1" * 21)]),
                        ("pg-profiles", ["db", "main", "0"]), ("pg-profiling", ["db", "main", "2026-11-30 10:15:00"]),
                        ("pg-profiling", ["db", "main", "2026-11-30T10:15:00'--"]), ("pg-profiling", ["db", "main"]),
                        ("pg-profiling", ["db", "main", "٢٠٢٦-11-30T10:15:00"])):
        with pytest.raises(composehelper.HelperError):
            composehelper.commands(tmp_path, action, bad)
    for name in ("pg-profiles", "pg-profiling"):
        assert name in composehelper.WITH_ARGUMENTS and "PGCONNECT_TIMEOUT=5" in composehelper.SCRIPTS[name]
        assert "PGCONNECT_TIMEOUT=5" in composehelper.SCRIPTS["machine-" + name]
    for read in (composehelper.PROFILES_QUERY, composehelper.PROFILE_SQL_QUERY):
        assert read.startswith("BEGIN TRANSACTION READ ONLY; SET LOCAL statement_timeout = '10s'; SELECT json_build_object(")
        assert read.endswith(")::jsonb") and read.count(";") == 2
    # the values passed (Carlo: «i parametri passati»), the statement without them where Odoo wrote none; 300 at most
    assert "left(coalesce(nullif(e->>'full_query', ''), e->>'query'), 300)" in composehelper.PROFILE_SQL_QUERY
    assert "LIMIT 500" in composehelper.PROFILES_QUERY
    for write in (composehelper.PROFILING_SET, composehelper.PROFILING_DELETE):
        assert write.startswith("SET statement_timeout = '10s'; DO $$BEGIN") and write.rstrip().endswith(")::jsonb")
        for signal in ("base_cache_signaling'", "base_cache_signaling_default'", "orm_signaling_stable"):
            assert signal in write
        assert "ir_config_parameter" in write and "ir_profile" not in write
        # only the parameter of the window is written
        assert set(re.findall(r"key = '([^']+)'", write)) == {composehelper.PROFILING_KEY}


async def test_a_venv_s_profiler_through_psql_as_odoo_connects(monkeypatch, env):
    asked = []

    async def capture(cmd, env=None, timeout=None, **kw):
        asked.append((cmd, env))
        return 0, json.dumps({"before": None, "until": "2026-11-30 10:15:00"})
    monkeypatch.setattr(ops, "capture", capture)
    venv = env["settings"].servers["srv"].test
    found = await instanceprofile.set_window(venv, "2026-11-30T10:15:00")
    cmd, environ = asked[-1]
    assert found["until"] == "2026-11-30 10:15:00" and environ["PGDATABASE"] == "DB_test"
    assert cmd[-1] == composehelper.profiling_query("2026-11-30T10:15:00") and "connect_timeout=5" in cmd


async def test_the_page_of_the_detail(workspaces, client):  # noqa: F811
    """The rows open their detail; one primary at most in the whole page and none in the tab, every button with a
    title other than its text, no browser dialog, the page's prefix, tokens only."""
    for who in ("admin", "mario", "luca"):
        page = (await client.get("/servers/srv", headers=post_as(who) if who != "admin" else {"Authorization": AUTH})).text
        panel = page[page.index('<section class="tab-panel panel mon" data-panel="monitor"'):]
        panel = panel[:panel.index("<style>")]
        assert ("data-mon-page " in panel) == (who != "luca"), who
        assert 'class="primary' not in panel and "<details open" not in panel
        for match in re.finditer(r'<(button|summary)\b([^>]*)>(.*?)</\1>', panel, flags=re.S):
            title = re.search(r'title="([^"]*)"', match.group(2))
            text = re.sub(r"<[^>]+>", "", match.group(3)).strip()
            assert title and title.group(1) and title.group(1) != text, match.group(0)[:120]
        if who == "mario":
            assert 'data-api="/api/servers/srv/production/monitor/page"' in panel
    template = (Path(im.__file__).parent / "templates" / "server.html").read_text(encoding="utf-8")
    assert 'data-api="{{ prefix }}/api/servers/{{ server.name }}/{{ inst.role }}/monitor/page"' in template
    assert 'data-profiling="{{ prefix }}/api/servers/{{ server.name }}/{{ inst.role }}/profiling"' in template
    script = template[template.index("// The detail of a row of the slowest pages"):]
    script = script[:script.index("</style>")]
    for word in ("alert(", "confirm(", "prompt(", "#fff", "#000", "rgb(", "px solid #"):
        assert word not in script, word
    assert "omniaAsk(" in script and "window.omniaMonitorPage.drawn(table, q.pages, data.period)" in template
    assert re.findall(r"color: var\(--[a-z0-9-]+\)", script) and not re.findall(r"color: #", script)
    it = json.loads((Path(im.__file__).parent / "i18n" / "it" / "server.json").read_text(encoding="utf-8"))
    assert it["not of Odoo"] == "non di Odoo" and it["Profile…"] == "Profila…" and it["Close now"] == "Chiudi adesso"
    assert "Attiva Profiling" in it["Only the sessions of the users who switch profiling on in Odoo are recorded: in debug "
                                    "mode, the bug icon › Enable profiling."]


def test_a_model_method_is_read_only_after_an_rpc_and_only_as_a_name_of_the_code():
    """The review of 30/11: method_of("/web/login#mario.rossi") gave «mario.rossi» to a workspace's admin. Only the RPC
    endpoints' fragment is read, and only a lower-case model.method of METHOD_MOST characters."""
    assert odoolog.method_of("/web/login#mario.rossi", "/web/login") is None
    assert odoolog.method_of("/my/orders/7#section.two", "/my/orders/<n>") is None
    assert odoolog.method_of("/xmlrpc/2/object#res.partner.read", "/xmlrpc/<n>/object") == "res.partner.read"
    assert odoolog.method_of("/jsonrpc#sale.order.action_confirm", "/jsonrpc") == "sale.order.action_confirm"
    assert odoolog.method_of("/web/dataset/call_button#sale.order.action_confirm",
                             "/web/dataset/call_button") == "sale.order.action_confirm"
    assert odoolog.method_of("/xmlrpc/2/object#Mario.Rossi", "/xmlrpc/<n>/object") is None
    assert odoolog.method_of("/xmlrpc/2/object#" + "a" * 60 + ".read", "/xmlrpc/<n>/object") is None
    assert odoolog.method_of("/xmlrpc/2/object#nodot", "/xmlrpc/<n>/object") is None


async def test_a_ci_token_reaches_no_linked_omniacli(workspaces, client):  # noqa: F811
    """The link carries the role only: through call_linked a CI token would be an admin on the far side, where its
    refusals (NOT_FOR_CI, token_ci) never fire. It reaches no linked OmniaCLI, and its list does not show them."""
    found = await tokens(client)
    ci = {**HEADERS, **found["ci"]}
    listed = {t["name"] for t in (await rpc(client, "tools/list", headers=ci)).json()["result"]["tools"]}
    assert not {"list_links", "linked_tools", "call_linked"} & listed
    for tool, args in (("call_linked", {"link": "lab4", "tool": "profiling_open",
                                        "arguments": {"server_name": "srv", "role": "production", "minutes": 15}}),
                       ("linked_tools", {"link": "lab4"}), ("list_links", {})):
        # call_linked's own argument «tool» clashes with call()'s: the JSON-RPC by hand
        answer = (await rpc(client, "tools/call", {"name": tool, "arguments": args}, headers=ci)).json()
        assert answer["result"]["isError"] and "A CI token reaches no linked OmniaCLI" in json.dumps(answer), (tool, answer)
    admin = {**HEADERS, **found["admin"]}
    assert {"list_links", "linked_tools", "call_linked"} <= {
        t["name"] for t in (await rpc(client, "tools/list", headers=admin)).json()["result"]["tools"]}
    assert "error" not in json.dumps(await call(client, "list_links", headers=admin))


async def test_an_expired_window_never_taken_for_the_customers_value(tmp_path, monkeypatch):
    """The review of 30/11: after a window of OmniaCLI's that ended by itself, never closed, a second opening read that
    expired time as the value before, and the close wrote it back instead of taking the parameter away."""
    profiling = instanceprofile.Profiling(InstanceHistory(tmp_path / "monitor"))
    written = []
    values = {"v": None}

    async def run(instance, action, argument, query):
        if action == "pg-profiles":
            return {"version": "18.0.1.3", "until": values["v"], "now": "2026-11-30 12:00:00", "profiles": []}
        written.append(argument)
        before, values["v"] = values["v"], None if argument == "-" else argument.replace("T", " ")
        return {"before": before, "until": values["v"]}
    monkeypatch.setattr(instanceprofile, "_run", run)

    class Inst:
        key = "acme/production"
    now = instanceprofile.utc_time("2026-11-30 10:00:00")
    await profiling.open(Inst, 15, "carlo", now=now)
    await profiling.open(Inst, 15, "carlo", now=now + 7200)  # the first ended by itself at 10:15, never closed
    assert profiling.load(Inst.key)["before"] is None
    await profiling.close(Inst, "carlo", now=now + 7260)
    assert written[-1] == "-" and values["v"] is None


async def test_closing_an_odoo_before_15_writes_nothing(tmp_path, monkeypatch):
    """The review of 30/11: the close wrote the parameter on an Odoo without a profiler (REST, MCP); it asks first."""
    calls = []

    async def run(instance, action, argument, query):
        calls.append(action)
        raise instanceprofile.NoProfiler()
    monkeypatch.setattr(instanceprofile, "_run", run)

    class Inst:
        key = "acme/production"
    with pytest.raises(instanceprofile.NoProfiler):
        await instanceprofile.Profiling(InstanceHistory(tmp_path / "monitor")).close(Inst, "carlo")
    assert calls == ["pg-profiles"]


def test_the_times_are_not_told_from_part_of_the_calls():
    """The review of 30/11: in the 14 days after the upgrade the hours written before have no classes; the median and
    1 in 20 read from the others alone would be told as the page's. Not told, and the calls without classes said."""
    path = "/web/dataset/call_button"
    old = {"t": HOUR - 7200, "y": "pages", "p": {path: [40, 120000, 9000]}}
    new = {"t": HOUR, "y": "pages", "p": {path: [10, 1000, 200, [10], []]}}
    found = monitordetail.page_detail([old, new], {}, path, "24h", NOW)
    assert found["count"] == 50 and found["unclassed"] == 40 and found["median"] is None and found["p95"] is None
    only_new = monitordetail.page_detail([new], {}, path, "24h", NOW)
    assert only_new["unclassed"] == 0 and only_new["median"] is not None


def test_the_page_says_the_values_are_the_customers():
    template = (Path(im.__file__).parent / "templates" / "server.html").read_text(encoding="utf-8")
    machine = template[template.index('<div class="mon-prof" data-mon-prof>'):]
    machine = machine[:machine.index("{% endif %}")]
    assert "they are the customer's data" in machine
    assert "unclassed" in template and "lineNoTimes" in template
