# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The monitor's history follows its instance to another machine (AD-019 slice 5, §19.7 question 3, Carlo's
«la storia segue l'istanza»): what travels and what does not, the log's cursor reset, the merge on a machine that has
history of the same key, the cap, the machine left keeping nothing, and the routes of the move and of its return."""

import asyncio
import base64
import gzip
import json
import time
import types

import httpx
import pytest

from omniacli import instancelog, instancemonitor, instancespace, placement
from omniacli.instancemonitor import InstanceHistory

from .test_app import AUTH
from .test_move_back import FAR, host_it
from .test_staging_dialog import acme, two  # noqa: F401 - the fixtures
from .test_workspaces import workspaces  # noqa: F401 - the workspaces fixture

KEY = "acme-odoo/production"
DAY = 86400
# a fixed instant, in UTC whatever the zone of the machine running the tests: 30/11/2026 12:00 UTC
NOW = 1796040000


def fourteen_days(history: InstanceHistory, key: str = KEY, now: float = NOW, every: int = 3600) -> int:
    """A point of the load every hour for 14 days (the cluster's series in it), a log record and a page hour each
    day: the points written."""
    start = int(now - 13 * DAY) // 300 * 300
    points = [{"t": t, "n": 60, "oc": 3.5, "ocx": 9.0, "om": 400, "omx": 420, "pc": 12.0, "pcx": 30.0, "pm": 900,
               "pmx": 950, "ck": 5, "up": 5} for t in range(start, int(now) - 600, every)]
    logs = [{"t": t, "y": "log", "rq": 10, "e": 0} for t in range(start, int(now) - 600, DAY)]
    pages = [{"t": t // 3600 * 3600, "y": "pages", "p": {"/web": [3, 30, 12, [3]]}} for t in range(start, int(now) - 600, DAY)]
    history.add(key, points + logs + pages, now)
    return len(points)


def the_rest(history: InstanceHistory, key: str = KEY) -> None:
    """Beside the days: the log's cursor of this machine's container, the mail's reading, the space's 400 days and
    its last reading, the profiler's window."""
    folder = history.folder(key)
    (folder / instancelog.CURSOR).write_text(json.dumps({
        "container": "a" * 64, "inode": 77, "pos": 123456, "at": NOW - 100, "state": None, "reached": NOW - 120,
        "spans": {str(NOW // 300 * 300): {"rq": 4}}, "hours": {str(NOW // 3600 * 3600): {"/web": [4, 40, 12, [4]]}}}))
    (folder / "mail.json").write_text(json.dumps({"at": NOW - 100, "state": None, "marks": [[NOW - DAY, 901]]}))
    (folder / instancespace.FILE).write_text("".join(
        json.dumps({"t": NOW - d * DAY, "d": time.strftime("%Y-%m-%d", time.gmtime(NOW - d * DAY)), "db": 10 ** 7,
                    "at": 10 ** 8, "n": 50}) + "\n" for d in range(300, -1, -1)))
    (folder / instancespace.STATE).write_text(json.dumps({"at": NOW - 100, "state": None}))
    (folder / "profiling.json").write_text(json.dumps({"until": NOW + 600, "by": "carlo"}))


def test_the_history_travels_whole_and_the_cursor_of_the_machine_left_does_not(tmp_path):
    here, there = InstanceHistory(tmp_path / "lab3"), InstanceHistory(tmp_path / "lab4")
    written = fourteen_days(here)
    the_rest(here)
    packed = here.pack(KEY, NOW)
    assert packed["format"] == instancemonitor.TRAVEL_FORMAT and packed["bytes"] <= instancemonitor.CAP_BYTES
    came = there.arrive(KEY, json.loads(json.dumps(packed)), NOW)  # as it goes in a JSON body
    assert came["days"] == 14
    folder = there.folder(KEY)
    # the 7 and 14 days whole on the other machine: every point, log record and hour of pages
    for days in (7, 14):
        assert there.points(KEY, NOW - days * DAY) == [
            {k: v for k, v in p.items() if k not in instancemonitor.MACHINE_FIELDS}
            for p in here.points(KEY, NOW - days * DAY)]
        assert there.points(KEY, NOW - days * DAY, "log") == here.points(KEY, NOW - days * DAY, "log")
        assert there.points(KEY, NOW - days * DAY, "pages") == here.points(KEY, NOW - days * DAY, "pages")
    assert len(there.points(KEY, 0)) == written and there.started(KEY) == here.started(KEY)
    # the machine's PostgreSQL is of the machine left: its series starts again there
    assert all(not set(instancemonitor.MACHINE_FIELDS) & set(p) for p in there.points(KEY, 0))
    # the space's 400 days and the mail's reading (of the database that travelled) arrive as they were
    assert instancespace.InstanceSpace(there).points(KEY) == instancespace.InstanceSpace(here).points(KEY)
    assert json.loads((folder / "mail.json").read_text())["marks"] == [[NOW - DAY, 901]]
    # the log's cursor: where in the container of the machine left is meaningless there; the spans and hours stay
    cursor = json.loads((folder / instancelog.CURSOR).read_text())
    assert not {"container", "inode", "pos"} & set(cursor) and cursor[instancemonitor.ARRIVED] == 1
    assert cursor["spans"][str(NOW // 300 * 300)]["rq"] == 4
    assert list(cursor["hours"]) == [str(NOW // 3600 * 3600)]
    # the profiler's window never travels, nor the space's last reading
    assert not (folder / "profiling.json").exists() and not (folder / instancespace.STATE).exists()
    # 600 in folders of 700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in folder.iterdir())
    assert folder.stat().st_mode & 0o777 == 0o700 and folder.parent.stat().st_mode & 0o777 == 0o700


def test_the_machine_left_keeps_nothing_and_the_other_roles_stay(tmp_path):
    here = InstanceHistory(tmp_path / "lab3")
    fourteen_days(here)
    fourteen_days(here, "acme-odoo/staging")
    here.drop(KEY)
    assert not here.folder(KEY).exists() and here.points(KEY, 0) == [] and here.last(KEY) is None
    assert here.points("acme-odoo/staging", 0)
    here.drop("acme-odoo/staging")
    assert not (tmp_path / "lab3" / "acme-odoo").exists()
    assert here.pack(KEY, NOW) is None


def test_the_machine_that_has_history_of_the_same_key_merges_it(tmp_path):
    """The receiving machine had measured the instance already (its first minutes there, or a history of before):
    for the same record the machine it ran on wins, the rest of both stays."""
    here, there = InstanceHistory(tmp_path / "lab3"), InstanceHistory(tmp_path / "lab4")
    fourteen_days(here)
    the_rest(here)
    t = int(NOW) // 300 * 300 - 3600
    there.add(KEY, [{"t": t, "n": 1, "oc": 99.0}, {"t": t + 7200, "n": 1, "oc": 1.0}], NOW)
    (there.folder(KEY) / instancespace.FILE).write_text(json.dumps(
        {"t": NOW + 60, "d": time.strftime("%Y-%m-%d", time.gmtime(NOW)), "db": 1, "at": 1, "n": 1}) + "\n")
    (there.folder(KEY) / instancelog.CURSOR).write_text(json.dumps({
        "container": "b" * 64, "inode": 5, "pos": 10, "state": None, "spans": {str(NOW // 300 * 300): {"rq": 1}}}))
    there.arrive(KEY, here.pack(KEY, NOW), NOW)
    found = {p["t"]: p for p in there.points(KEY, 0)}
    assert found[t]["oc"] == 3.5  # the same span: the machine it ran on
    assert found[t + 7200]["oc"] == 1.0  # measured only here: kept
    assert len(found) == len(here.points(KEY, 0)) + 1
    space = instancespace.InstanceSpace(there).points(KEY)
    assert len(space) == 301 and space[-1]["db"] == 1  # a day read on both: its later reading
    cursor = json.loads((there.folder(KEY) / instancelog.CURSOR).read_text())
    # this machine reads the log of the instance here already: where it is stays, the spans of both are summed
    assert cursor["container"] == "b" * 64 and cursor["pos"] == 10 and instancemonitor.ARRIVED not in cursor
    assert cursor["spans"][str(NOW // 300 * 300)]["rq"] == 5
    # its first read here (just before it started) is no «not yet» once the history came: the page shows its counts
    first = instancemonitor.arrived_cursor({"container": "b" * 64, "inode": 5, "pos": 10, "state": "not_yet"}, {})
    assert first["state"] is None and first["pos"] == 10


def test_what_arrives_stays_within_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(instancemonitor, "CAP_BYTES", 60_000)
    here, there = InstanceHistory(tmp_path / "lab3"), InstanceHistory(tmp_path / "lab4")
    fourteen_days(here, every=300)  # ≈ 4,000 points: past the cap, the oldest days went already here
    packed = here.pack(KEY, NOW)
    assert len(gzip.decompress(base64.b64decode(packed["gz"]))) <= 2 * 60_000
    fourteen_days(there, every=300)
    there.arrive(KEY, packed, NOW)
    size = sum(p.stat().st_size for p in there.folder(KEY).glob("*.jsonl"))
    assert size <= 60_000
    # today is never what goes
    assert there.points(KEY, NOW - DAY / 2)


def test_what_is_not_a_history_does_not_arrive(tmp_path):
    there = InstanceHistory(tmp_path / "lab4")
    bomb = base64.b64encode(gzip.compress(b"0" * (3 * instancemonitor.CAP_BYTES))).decode()
    for bad in (None, {}, {"format": 2, "gz": ""}, {"format": 1, "gz": "not base64!"},
                {"format": 1, "gz": base64.b64encode(b"plain").decode()}, {"format": 1, "gz": bomb}):
        with pytest.raises(ValueError):
            there.arrive(KEY, bad, NOW)
    # only the files that travel are written: no path, no other name
    files = {"../../etc/passwd": "x", "profiling.json": "{}", "2026-11-30.jsonl": json.dumps({"t": NOW, "n": 1}) + "\n"}
    raw = base64.b64encode(gzip.compress(json.dumps(files).encode())).decode()
    there.arrive(KEY, {"format": 1, "gz": raw}, NOW)
    assert sorted(p.name for p in there.folder(KEY).iterdir()) == ["2026-11-30.jsonl"]
    assert not (tmp_path / "etc").exists()
    with pytest.raises(ValueError):
        there.arrive("../x/production", {"format": 1, "gz": raw}, NOW)


async def test_an_arrived_cursor_reads_the_container_from_its_start(tmp_path, monkeypatch):
    """The first read on the machine it arrived on takes the log of its container from the start (its whole life
    there), with no gap said for it, and counts it: no «not yet»."""
    history = InstanceHistory(tmp_path / "lab4")
    history.folder(KEY).mkdir(parents=True)
    (history.folder(KEY) / instancelog.CURSOR).write_text(json.dumps({"spans": {}, "hours": {}, "arrived": 1}))
    asked = []

    async def read_compose(instance, where, most=instancelog.CATCH_UP):
        asked.append(dict(where))
        line = ("2026-11-30 11:58:01,000 7 INFO db werkzeug: 10.0.0.1 - - [30/Nov/2026 11:58:01] "
                '"GET /web HTTP/1.0" 200 - 3 0.002 0.010')
        return [line], {"container": "c" * 64, "inode": 9, "pos": 300}, "recreated", False
    monkeypatch.setattr(instancelog, "read_compose", read_compose)
    inst = types.SimpleNamespace(key=KEY, restart=types.SimpleNamespace(type="compose", service=str(tmp_path)))
    reader = instancelog.InstanceLog(types.SimpleNamespace(servers={}), history)
    assert await reader.read(inst, NOW) == 1
    assert asked == [{"container": instancelog.ARRIVED_CONTAINER, "inode": 1, "pos": 0}]
    cursor = reader.load_cursor(KEY)
    assert cursor["container"] == "c" * 64 and "arrived" not in cursor and cursor["state"] is None
    assert history.points(KEY, 0, "gap") == [] and history.points(KEY, 0, "log")
    # the next read goes on from there
    await reader.read(inst, NOW + 300)
    assert asked[-1] == {"container": "c" * 64, "inode": 9, "pos": 300}


# --- the routes of the machines ------------------------------------------------------------------------------------

async def wait_job(client, job_id, headers):
    end = time.monotonic() + 30
    while time.monotonic() < end:
        data = (await client.get(f"/api/jobs/{job_id}", headers=headers)).json()
        if data["status"] in ("success", "failed", "interrupted", "stopped"):
            return data
        await asyncio.sleep(0.05)
    raise AssertionError("job did not finish")


async def test_the_host_merges_what_its_home_gives_and_gives_it_back_to_its_home_only(two, acme, env):
    host_it(two, env["settings"])
    home = InstanceHistory(env["settings"].jobs_dir.parent / instancemonitor.FOLDER)
    fourteen_days(home, now=time.time())
    far = two.far.state.instance_history
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=two.far), base_url="http://far.test") as c:
        resp = await c.post("/api/placements/acme/odoo/sync", headers=FAR, json={"monitor": home.pack(KEY)})
        done = await wait_job(c, resp.json()["job"], FAR)
        assert done["status"] == "success" and done["result"]["monitor"] is True
        assert len(far.points(KEY, time.time() - 14 * DAY)) == len(home.points(KEY, time.time() - 14 * DAY))
        # at the end of its return the home takes it from here; nobody else does
        given = (await c.get("/api/placements/acme/odoo/monitor", headers=FAR)).json()["monitor"]
        # as many days as the home gave (14, or 13 in the first minutes after midnight UTC: no point yet today)
        days = sum(1 for n in instancemonitor.unpacked(home.pack(KEY)) if instancemonitor.DAY_FILE.fullmatch(n))
        assert days >= 13 and sum(1 for n in instancemonitor.unpacked(given) if instancemonitor.DAY_FILE.fullmatch(n)) == days
        assert (await c.get("/api/placements/acme/odoo/monitor", headers={"Authorization": AUTH})).status_code in (401, 403)
        assert (await c.get("/api/placements/beta/odoo/monitor", headers=FAR)).status_code == 404
        # a history that is not one is said in the job, and the rest of the sync goes on
        resp = await c.post("/api/placements/acme/odoo/sync", headers=FAR, json={"monitor": {"format": 1, "gz": "?"}})
        done = await wait_job(c, resp.json()["job"], FAR)
        assert done["status"] == "success" and done["result"]["monitor"] is False
        # leave with the history taken by the home: none stays here
        placement.Hosted(two.far_settings.jobs_dir.parent).put("acme", {"home": "inaria", "instances": {
            "odoo": {"state": "returning"}}})
        resp = await c.post("/api/placements/acme/odoo/back/leave", headers=FAR, json={"monitor": True})
        done = await wait_job(c, resp.json()["job"], FAR)
        assert done["status"] == "success", done
        assert not far.folder(KEY).exists()


async def test_the_stopped_copy_of_an_instance_that_left_is_not_measured(two, acme, env):
    """Its history went with it: a copy stopped here (moved, gone back, handed over) does not start one again."""
    host_it(two, env["settings"], state="returned")
    measured = two.far.state.instance_recorder.measured
    assert measured(KEY) is False
    host_it(two, env["settings"], state="placed")
    assert measured(KEY) is True and measured("acme-odoo/staging") is False


def test_an_instance_about_to_start_here_reads_its_log_from_where_it_starts(tmp_path):
    """Before it starts here: where this machine read before goes (a stopped copy's container: the next read is a
    first one, from its end); with no container to read yet, the one its start makes is read from its start."""
    history = InstanceHistory(tmp_path / "lab3")
    path = history.folder(KEY) / instancelog.CURSOR
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"container": "a" * 64, "inode": 3, "pos": 99, "spans": {"1": {"rq": 2}}}))
    assert history.starting(KEY, False) is False
    assert json.loads(path.read_text()) == {"spans": {"1": {"rq": 2}}, "hours": {}, "reached": 0}
    # the first read found a container (its end): that is where the reading goes on
    path.write_text(json.dumps({"container": "b" * 64, "inode": 4, "pos": 7}))
    assert history.starting(KEY, True) is True and json.loads(path.read_text())["pos"] == 7
    # none found: the one that comes is read from its start
    path.write_text(json.dumps({"state": "unreadable", "spans": {"1": {"rq": 2}}}))
    assert history.starting(KEY, True) is False
    assert json.loads(path.read_text())[instancemonitor.ARRIVED] == 1
    assert oct(path.stat().st_mode & 0o777) == "0o600"


# --- after the review of 78f20ad ------------------------------------------------------------------------------------

def raw_pack(files: dict, ident: str | None = None) -> dict:
    """A history as another machine might send it, its files written by hand."""
    found = {"format": 1, "gz": base64.b64encode(gzip.compress(json.dumps(files).encode())).decode()}
    return {**found, "id": ident} if ident else found


def test_what_another_machine_writes_wrong_is_left_out_and_never_stops_the_arrival(tmp_path):
    there = InstanceHistory(tmp_path / "lab4")
    t = NOW // 300 * 300
    day = time.strftime("%Y-%m-%d", time.gmtime(t)) + ".jsonl"
    lines = [{"t": t, "y": [1]}, {"t": t, "y": 5}, {"t": t, "y": "log", "rq": "x", "h": "no", "kt": [["a"]]},
             {"t": True, "n": 1}, {"t": t + 300, "n": 2, "oc": "hot", "om": 3.5}, {"t": t, "y": "pages", "p": []},
             {"t": t + 300, "y": "pages", "p": {"/web": ["a", 1, 2], "/ok": [1, 10, 10, [1]]}},
             {"t": t, "y": "gap", "why": 7}, {"t": t, "y": "nobody-writes-this"}, {"t": t, "y": "mail", "mc": []}]
    files = {day: "".join(json.dumps(x) + "\n" for x in lines) + "[" * 50_000 + "\n",
             instancelog.CURSOR: json.dumps({"spans": [], "hours": {"1": "x"}, "reached": []}),
             "mail.json": json.dumps({"marks": "x", "received": [], "failed": {"1": []}, "at": "now"}),
             instancespace.FILE: json.dumps({"t": "x", "d": 3}) + "\n" + json.dumps(
                 {"t": NOW, "d": "2026-11-30", "db": "big", "at": 1}) + "\n",
             "٢٠٢٦-١١-٣٠.jsonl": json.dumps({"t": NOW + 999_999, "n": 1}) + "\n"}
    came = there.arrive(KEY, raw_pack(files), NOW)
    assert came["files"] == 4  # the day of Unicode digits is no day: it sorted after today and was never pruned
    assert not instancemonitor.travels("٢٠٢٦-١١-٣٠.jsonl")
    assert there.points(KEY, 0) == [{"t": t + 300, "n": 2, "om": 3.5}]
    assert there.points(KEY, 0, "log") == [{"t": t, "y": "log"}]
    assert [p["p"] for p in there.points(KEY, 0, "pages")] == [{"/ok": [1, 10, 10, [1]]}]
    assert there.points(KEY, 0, "gap") == [] and there.points(KEY, 0, "nobody-writes-this") == []
    assert there.points(KEY, 0, "mail") == [{"t": t, "y": "mail", "mr": 0, "mx": 0, "mc": {}}]
    cursor = json.loads((there.folder(KEY) / instancelog.CURSOR).read_text())
    assert cursor["spans"] == {} and cursor["hours"] == {} and cursor["reached"] == 0
    mail = json.loads((there.folder(KEY) / "mail.json").read_text())
    assert mail["marks"] == [] and mail["received"] == {} and mail["failed"] == {} and "at" not in mail
    assert instancespace.InstanceSpace(there).points(KEY) == [{"t": NOW, "d": "2026-11-30", "at": 1}]
    # a history whose JSON is nested past Python's limit is no history
    with pytest.raises(ValueError):
        there.arrive(KEY, {"format": 1, "gz": base64.b64encode(gzip.compress(b"[" * 3_000_000)).decode()}, NOW)


def test_the_span_of_the_switch_keeps_the_counts_of_both_machines(tmp_path):
    """The span the instance moved in was counted on both machines, different lines: the receiver's record of it
    and the sender's are summed, as their open spans in the cursor are."""
    there = InstanceHistory(tmp_path / "lab4")
    t = NOW // 300 * 300
    there.add(KEY, [{"t": t, "y": "log", "rq": 7, "h": [7] + [0] * 11}], NOW)
    day = time.strftime("%Y-%m-%d", time.gmtime(t)) + ".jsonl"
    there.arrive(KEY, raw_pack({day: json.dumps({"t": t, "y": "log", "rq": 3, "h": [3] + [0] * 11}) + "\n"}), NOW)
    found = there.points(KEY, 0, "log")
    assert len(found) == 1 and found[0]["rq"] == 10 and found[0]["h"][0] == 10


def test_the_same_history_arriving_again_changes_nothing(tmp_path):
    """A retried import, or an answer lost and the call made again: the same history (its id) merges once."""
    here, there = InstanceHistory(tmp_path / "lab3"), InstanceHistory(tmp_path / "lab4")
    fourteen_days(here)
    the_rest(here)
    packed = here.pack(KEY, NOW)
    assert instancemonitor.ARRIVAL_ID.fullmatch(packed["id"])
    first = there.arrive(KEY, packed, NOW)
    before = {p.name: p.read_text() for p in there.folder(KEY).iterdir()}
    again = there.arrive(KEY, packed, NOW)
    assert first["again"] is False and again["again"] is True
    assert {p.name: p.read_text() for p in there.folder(KEY).iterdir()} == before
    cursor = json.loads((there.folder(KEY) / instancelog.CURSOR).read_text())
    assert cursor["spans"][str(NOW // 300 * 300)]["rq"] == 4  # not 8
    # the ids kept never travel
    assert instancemonitor.ARRIVALS_FILE in before and not instancemonitor.travels(instancemonitor.ARRIVALS_FILE)
    # another history of the same key (a later move) does merge
    assert there.arrive(KEY, here.pack(KEY, NOW), NOW)["again"] is False


async def test_a_history_that_cannot_arrive_never_fails_what_it_comes_with(two, acme, env, monkeypatch):
    host_it(two, env["settings"])
    far = two.far.state.instance_history

    def broken(key, data, now=None):
        raise TypeError("something no one thought of")
    monkeypatch.setattr(far, "arrive", broken)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=two.far), base_url="http://far.test") as c:
        resp = await c.post("/api/placements/acme/odoo/sync", headers=FAR,
                            json={"monitor": {"format": 1, "gz": ""}, "deploys": {"deploys": []}})
        done = await wait_job(c, resp.json()["job"], FAR)
    assert done["status"] == "success" and done["result"]["monitor"] is False
    assert any("did not arrive (TypeError" in line for line in done["lines"])
