# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 3, «Fatti e colonna Dove»: the facts beside each copy (the machine's id, written after the copy, a
name that does not end in .ocpf); the rotation that deletes only this machine's copies (two machines, one server
name, one folder: 0 copies of the other deleted, facts read only of the candidates); places in /api/backups, the
REST API and MCP; the rows only off site with «Bring back here»; Delete with the box; a workspace's people never
read the machine's destination; the listing in memory, never waited for beyond WAIT (500 backups, first rows < 2 s)."""

import asyncio
import json
import time

from omniacli import backupcheck, destinations, offsite, offsitefacts, pullcrypto
from omniacli.jobs import Job

from .test_app import AUTH, POST, client, wait_job  # noqa: F401 - the client fixture
from .test_destinations import rclone  # noqa: F401 - the rclone fixture
from .test_mcp import call, token_headers
from .test_offsite_queue import NAME, SECRET, _default, _dest, _there
from .test_workspaces import basic, post_as, workspaces  # noqa: F401 - the workspaces fixture

OTHER = "b" * 32  # another machine's id: lab3 and lab4 with a server srv each, the same folder


def _job():
    return Job(id="t", title="t", instances=[], source="s")


async def _copy_of(dest, name, machine, there):
    """A copy with its facts as a machine of that id writes them."""
    there.mkdir(parents=True, exist_ok=True)
    (there / (name + destinations.SUFFIX)).write_bytes(b"sealed")
    await offsitefacts.put(_job(), dest, "srv/production", name + destinations.SUFFIX,
                           {"machine": machine, "server": "srv", "role": "production", "file": name})


async def _backup_now(client):  # noqa: F811
    resp = await client.post("/servers/srv/production/backup", headers=POST, data={})
    assert resp.status_code in (200, 303), resp.text
    found = [j for j in client.app.state.jobs.recent(20) if j.title.startswith("Backup") and "srv/production" in j.instances]
    job = await wait_job(client, found[0].id)
    assert job["status"] == "success", job["lines"]
    copy = await wait_job(client, job["result"]["offsite_jobs"][0])
    assert copy["status"] == "success", copy["lines"]
    return job, copy


async def _rows(client, headers=None, wait=True):  # noqa: F811
    resp = await client.get("/api/backups" + ("?wait=1" if wait else ""), headers=headers or {"Authorization": AUTH})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_a_copy_is_there_only_with_its_facts(client, env, rclone):  # noqa: F811
    settings = env["settings"]
    dest = _dest(rclone["root"])
    _default(settings, dest)
    await _backup_now(client)
    queue = client.app.state.offsite_queue
    there = _there(rclone)
    [copy] = list(there.glob("*.ocpf"))
    facts_file = there / (copy.name + offsitefacts.FACTS)
    # beside it, never ending in .ocpf: the release before lists no facts as a copy
    assert facts_file.is_file() and not facts_file.name.endswith(destinations.SUFFIX)
    assert [r["name"] for r in await destinations.listing(dest, "srv/production")] == [copy.name]
    # encrypted with the destination's key, in a context of their own (a copy's context does not open them)
    assert pullcrypto.is_encrypted_file(facts_file) and b"srv" not in facts_file.read_bytes()
    facts = await offsitefacts.read(dest, "srv/production", copy.name)
    backup = copy.name[:-len(destinations.SUFFIX)]
    entry = backupcheck.load(settings.backup_dir / "srv" / "production")[backup]
    assert facts["machine"] == queue.machine["id"] and len(facts["machine"]) == 32
    assert (facts["server"], facts["role"], facts["file"], facts["sha256"]) == ("srv", "production", backup,
                                                                               entry["sha256"])
    # the id stays in the machine's state (600), the same at the next start
    state = settings.jobs_dir.parent / offsitefacts.IDENTITY
    assert oct(state.stat().st_mode & 0o777) == "0o600"
    assert offsitefacts.identity(settings.jobs_dir.parent)["id"] == facts["machine"]
    # a copy without its facts is an upload interrupted, not there; one of the release before (born before) is
    names = {copy.name: (5, ""), "scheduled_DB_20991101_020000.zip.ocpf": (5, ""),
             "scheduled_DB_20200101_020000.zip.ocpf": (5, ""), facts_file.name: (1, "")}
    assert set(offsite.copies_in(names, queue.machine["facts_since"])) == {backup, "scheduled_DB_20200101_020000.zip"}
    # the facts of an id not ours: the secret is not in them
    assert SECRET not in json.dumps(facts)


async def test_the_rotation_deletes_only_this_machines_copies(client, env, rclone):  # noqa: F811
    """Two machines with a server srv copy to the same folder of the same destination (AD-016 constraint 4): the
    rotation of this one deletes 0 copies of the other, reads the facts only of the copies it would delete, and keeps
    its own last ones by its own count (the other's are not counted)."""
    settings = env["settings"]
    dest = _dest(rclone["root"])
    _default(settings, dest)
    queue = client.app.state.offsite_queue
    there = _there(rclone)
    mine, others = [], []
    for day in range(1, 6):
        for prefix in ("scheduled_", "pre-update_"):
            mine.append(f"{prefix}DB_production_202611{day:02d}_020000.zip")
            others.append(f"{prefix}DB_production_202611{day:02d}_030000.zip")
    folder = settings.backup_dir / "srv" / "production"
    folder.mkdir(parents=True)
    for name in mine:
        await _copy_of(dest, name, queue.machine["id"], there)
        # made here, still here: the receipts say this machine copied them
        (folder / name).write_bytes(b"zip")
        await backupcheck.record(folder / name)
        offsite.write_receipt(folder, name, NAME, copied="2026-11-06T00:00:00")
    for name in others:
        await _copy_of(dest, name, OTHER, there)
    # and one of a machine that has the same folder with another key: its facts do not open here, never this one's
    stranger = "pre-update_DB_production_20261101_040000.zip"
    await _copy_of(_dest(rclone["root"]), stranger, "c" * 32, there)
    others.append(stranger)
    resp = await client.post("/api/servers/srv/production/backup-schedule", headers=POST,
                             json={"enabled": True, "time": "02:30", "daily": 1, "weekly": 0, "monthly": 0})
    assert resp.status_code == 200
    before = len(rclone["asked"]())
    resp = await client.post("/api/schedules/backup.srv.production/run", headers=POST)
    job = await wait_job(client, resp.json()["job"])
    copy = await wait_job(client, job["result"]["offsite_jobs"][0])
    assert copy["status"] == "success", copy["lines"]
    left = {p.name for p in there.iterdir()}
    # the other machine's: every copy and its facts
    assert {n + destinations.SUFFIX for n in others} <= left
    assert {n + destinations.SUFFIX + offsitefacts.FACTS for n in others} <= left
    # this machine's: the automatic ones by its rotation (today's only), the last 3 before an update by its own count
    assert not [n for n in mine if n.startswith("scheduled_") and n + destinations.SUFFIX in left]
    assert sorted(n for n in mine if n.startswith("pre-update_") and n + destinations.SUFFIX in left) == \
        [f"pre-update_DB_production_202611{d:02d}_020000.zip" for d in (3, 4, 5)]
    assert not [n for n in left if n.startswith("pre-update_") and n.endswith("020000.zip.ocpf.facts")
                and n.split("_")[3] in ("20261101", "20261102")]
    assert "a copy of another machine, left" in "\n".join(copy["lines"])
    # the facts read, each once: of the other machine's copies, and of its own automatic ones the rotation here took
    # out with their receipts; never of its own still here (the receipts say they are its own), nor of its new copy
    read = [c["args"][1].rsplit("/", 1)[-1] for c in rclone["asked"]()[before:]
            if c["args"][0] == "copyto" and c["args"][1].startswith("omniacli:")]
    assert read and len(read) == len(set(read))
    assert set(read) <= {n + destinations.SUFFIX + offsitefacts.FACTS for n in others
                         + [m for m in mine if m.startswith("scheduled_")]}, read
    assert not [r for r in read if r.startswith("pre-update_") and "_020000" in r]
    # a second rotation reads none again: whose each copy is was kept
    before = len(rclone["asked"]())
    await queue.rotate_in(_job(), settings.instance("srv", "production"), dest)
    assert not [c for c in rclone["asked"]()[before:] if c["args"][0] == "copyto"]


async def test_places_one_row_per_backup_and_the_rows_only_off_site(client, env, rclone):  # noqa: F811
    settings = env["settings"]
    dest = _dest(rclone["root"])
    _default(settings, dest)
    await _backup_now(client)
    await asyncio.sleep(1.05)
    await _backup_now(client)
    data = await _rows(client)
    rows = [r for r in data["rows"] if r.get("file") and r["server"] == "srv" and r["role"] == "production"]
    assert len(rows) == 2 and len({r["file"] for r in rows}) == 2
    for row in rows:
        assert row["places"]["machine"] == {"present": True}
        assert [(p["destination"], p["state"]) for p in row["places"]["offsite"]] == [(NAME, "present")]
        assert row["places"]["offsite"][0]["copied"] and row["offsite_expected"]
    assert [d["state"] for d in data["destinations"]] == ["ready"] and not data["places_pending"]
    # the file here deleted (without the box): the copy stays, one row with the copy only, «Bring back here»
    gone = rows[0]["file"]
    resp = await client.post("/api/servers/srv/production/backups/delete", headers=POST, json={"file": gone})
    assert resp.status_code == 200 and resp.json()["offsite"] == []
    assert (_there(rclone) / (gone + destinations.SUFFIX)).is_file()
    data = await _rows(client)
    files = [r["file"] for r in data["rows"] if r.get("file")]
    assert len(files) == len(set(files))
    [only] = [r for r in data["rows"] if r.get("file") == gone]
    assert only["here"] is False and only["places"]["machine"] == {"present": False}
    assert [p["destination"] for p in only["places"]["offsite"]] == [NAME]
    assert only["can_fetch"] and not only["download"] and not only["can_stage"] and not only["can_instance"]
    # the Backups tab: the same, one entry for each backup
    tab = (await client.get("/api/servers/srv/production/backups?offsite=1&wait=1",
                            headers={"Authorization": AUTH})).json()
    assert sorted((f["file"], f["here"]) for f in tab) == sorted((r["file"], r["file"] != gone) for r in rows)
    # brought back: its SHA-256 checked against the facts, its time as when it was made, then a row with two places
    resp = await client.post("/api/servers/srv/production/remote-backups/fetch", headers=POST, json={"file": gone})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success" and "its SHA-256 is the one written" in "\n".join(job["lines"]), job["lines"]
    back = settings.backup_dir / "srv" / "production" / gone
    assert back.is_file() and abs(back.stat().st_mtime - time.mktime(time.strptime(gone[-19:-4], "%Y%m%d_%H%M%S"))) < 2
    data = await _rows(client)
    [row] = [r for r in data["rows"] if r.get("file") == gone]
    assert row.get("here") is not False and [p["destination"] for p in row["places"]["offsite"]] == [NAME]
    # nothing queued again for it: it is there already
    assert client.app.state.offsite_queue.scan() == []
    # REST and MCP say the same
    admin = await token_headers(client, "boss", "admin")
    rest = await client.get("/api/v1/instances/srv/production/backups", headers={"Authorization": admin["Authorization"]})
    assert rest.status_code == 200, rest.text
    assert {r["file"] for r in rest.json()} == {r["file"] for r in rows}
    assert all(r["places"]["offsite"][0]["destination"] == NAME for r in rest.json())
    listed = await call(client, "list_backups", headers=admin, server_name="srv", role="production")
    assert {r["file"] for r in listed} == {r["file"] for r in rows}
    assert all(r["places"]["offsite"][0]["destination"] == NAME for r in listed)


async def test_a_copy_of_another_machine_is_never_brought_nor_deleted(client, env, rclone):  # noqa: F811
    settings = env["settings"]
    dest = _dest(rclone["root"])
    _default(settings, dest)
    await _backup_now(client)
    queue = client.app.state.offsite_queue
    there = _there(rclone)
    theirs = "DB_production_20261128_030000.zip"
    await _copy_of(dest, theirs, OTHER, there)
    resp = await client.post("/api/servers/srv/production/remote-backups/fetch", headers=POST, json={"file": theirs})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "failed" and "another machine" in job["error"]
    assert not (settings.backup_dir / "srv" / "production" / theirs).exists()
    # known now: not a row of this machine any more
    data = await _rows(client)
    assert theirs not in {r.get("file") for r in data["rows"]}
    # with the box, it is refused, and nothing of it deleted there
    resp = await client.post("/api/servers/srv/production/backups/delete", headers=POST,
                             json={"file": theirs, "offsite": True})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "failed" and "not of this machine" in job["error"]
    assert (there / (theirs + destinations.SUFFIX)).is_file()
    # its own, with the box: the copy and its facts go, the access log says it
    [own] = [r["file"] for r in data["rows"] if r.get("file")]
    resp = await client.post("/api/servers/srv/production/backups/delete", headers=POST,
                             json={"file": own, "offsite": True})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success" and job["result"]["offsite"] == [NAME], job["lines"]
    assert not (there / (own + destinations.SUFFIX)).exists()
    assert not (there / (own + destinations.SUFFIX + offsitefacts.FACTS)).exists()
    assert not (settings.backup_dir / "srv" / "production" / own).exists()
    log = (settings.logs_dir / "access.jsonl").read_text()
    assert "delete off-site copy" in log and f"srv/production/{own} in {NAME}" in log
    assert queue.listings.current(dest) is not None


async def test_a_workspaces_people_read_no_name_of_the_machines_destination(workspaces, client, env, rclone):  # noqa: F811
    settings = env["settings"]
    dest = _dest(rclone["root"])
    _default(settings, dest)
    await _backup_now(client)
    data = await _rows(client, headers=basic("mario"))
    text = json.dumps(data)
    for word in (NAME, str(rclone["root"]), "copies/odoo", "sftp", SECRET):
        assert word not in text, word
    [row] = [r for r in data["rows"] if r.get("file")]
    assert [(p["destination"], p["state"]) for p in row["places"]["offsite"]] == [("", "present")]
    assert not row["can_delete_offsite"]
    tab = (await client.get("/api/servers/srv/production/backups?offsite=1&wait=1", headers=basic("mario"))).text
    assert NAME not in tab and str(rclone["root"]) not in tab
    # the box is never theirs
    resp = await client.post("/api/servers/srv/production/backups/delete", headers=post_as("mario"),
                             json={"file": row["file"], "offsite": True})
    assert resp.status_code == 403
    assert (_there(rclone) / (row["file"] + destinations.SUFFIX)).is_file()


async def test_the_listing_is_never_waited_for_beyond_wait(client, env, rclone, monkeypatch):  # noqa: F811
    """500 backups: the first rows in < 2 s whatever the destination; a destination that does not answer is
    «slow» after WAIT, the rows there all the same (UX-016 §18 criterion 13)."""
    settings = env["settings"]
    dest = _dest(rclone["root"])
    _default(settings, dest)
    folder = settings.backup_dir / "srv" / "production"
    folder.mkdir(parents=True)
    receipts = {}
    for n in range(500):
        name = f"scheduled_DB_production_2026{1 + n // 28 % 11:02d}{1 + n % 28:02d}_{n % 24:02d}0000.zip"
        (folder / name).write_bytes(b"zip")
        receipts[name] = {"sha256": "0" * 64, "here": True, "offsite": {NAME: {"copied": "2026-11-01T00:00:00"}}}
    backupcheck.save(folder, receipts)
    hold = asyncio.Event()

    async def silent(d):
        await hold.wait()
        return {}
    monkeypatch.setattr(offsite, "list_all", silent)
    monkeypatch.setattr(offsite, "WAIT", 0.5)
    started = time.monotonic()
    data = await _rows(client, wait=False)
    assert time.monotonic() - started < 2
    assert len([r for r in data["rows"] if r.get("file")]) == len(set(receipts))
    assert data["places_pending"] and [d["state"] for d in data["destinations"]] == ["reading"]
    # the copies said «being read» from the receipts meanwhile, never absent
    assert {p["state"] for r in data["rows"] if r.get("file") for p in r["places"]["offsite"]} == {"unknown"}
    started = time.monotonic()
    data = await _rows(client, wait=True)
    assert 0.4 < time.monotonic() - started < 2.5
    assert [d["state"] for d in data["destinations"]] == ["slow"] and not data["places_pending"]
    hold.set()
    await asyncio.sleep(0.05)
    data = await _rows(client, wait=True)
    assert [d["state"] for d in data["destinations"]] == ["ready"]


async def test_a_destination_that_cannot_be_read_is_one_row(client, env, rclone):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"] / "stopped"))
    folder = settings.backup_dir / "srv" / "production"
    folder.mkdir(parents=True)
    (folder / "DB_production_20261130_020000.zip").write_bytes(b"zip")
    await backupcheck.record(folder / "DB_production_20261130_020000.zip")
    data = await _rows(client)
    [state] = data["destinations"]
    assert state["state"] == "error" and "no such host" in state["error"] and state["destination"] == NAME
    [row] = [r for r in data["rows"] if r.get("file")]
    assert row["places"]["machine"]["present"] and row["places"]["offsite"] == []
