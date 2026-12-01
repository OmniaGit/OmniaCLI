# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 7, «Caricamento» (§16.8, UX-016 §9 and criterion 9): a database uploaded to a workspace's import area
stays 30 days on the machine and goes, by the same queue, to the machine's default destination (never a workspace's),
in _uploads/<workspace>/, with its facts; without a default it stays here only and is no thing to look at; off site
it expires 30 days after it was uploaded (not the date in its name), only this machine's copies; Delete takes the two;
a workspace's people never read the machine's destination; a machine stopped lists its uploaded copies and one of them
is restored on another machine."""

import datetime
import json
import os
import time

import pytest

pytest.importorskip("mcp")  # the restore code is MCP's restore_new_instance

from omniacli import destinations, offsite, offsitefacts, offsitestopped, ops  # noqa: E402

from .test_app import POST, client, wait_job  # noqa: E402,F401 - the client fixture
from .test_destinations import rclone  # noqa: E402,F401 - the rclone fixture
from .test_from_backup import ADMIN, people, upload  # noqa: E402,F401 - the people fixture
from .test_mcp_restore import backup_zip, restoring  # noqa: E402,F401
from .test_offsite_central import POST as CENTRAL_POST, pair  # noqa: E402,F401
from .test_offsite_facts import _job  # noqa: E402
from .test_offsite_queue import NAME, SECRET, _default, _dest, _watch  # noqa: E402
from .test_offsite_restore import elsewhere, job_of, plan_params  # noqa: E402,F401
from .test_offsite_stopped import stopped  # noqa: E402,F401
from .test_workspaces import basic, post_as  # noqa: E402

OTHER = "b" * 32


def _server(client):  # noqa: F811
    """The uploads folder of this machine in a destination (a tag of its id)."""
    return client.app.state.offsite_queue.uploads_server()


def _uploads(rclone, client, ws="acme"):  # noqa: F811
    return rclone["root"] / "copies" / "odoo" / _server(client) / ws


def _real_times(monkeypatch):
    """The fake rclone says each file's own time in its listing (not the fixed one): the expiry reads it."""
    monkeypatch.setenv("FAKE_RCLONE_REAL_MTIME", "1")
    monkeypatch.setattr(ops, "_ENV", {**ops._ENV, "FAKE_RCLONE_REAL_MTIME": "1"})


async def _uploaded(client, tmp_path, name="acme.zip", headers=POST, ws="acme"):  # noqa: F811
    resp = await upload(client, ws, name, backup_zip(tmp_path / name).read_bytes(), headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_an_upload_stays_thirty_days_and_goes_to_the_default(people, client, env, rclone, tmp_path):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    before = len((await _watch(client))[1])
    places = (await client.get("/api/imports/places", headers=ADMIN)).json()
    assert places["keep_days"] == 30 and places["offsite"] == {"destination": NAME, "hidden": False}
    done = await _uploaded(client, tmp_path)
    assert done["keep_days"] == 30
    expires = datetime.datetime.fromisoformat(done["expires"])
    assert 29.9 < (expires - datetime.datetime.now()).total_seconds() / 86400 <= 30
    assert done["offsite"]["destination"] == NAME and done["offsite"]["job"]
    copy = await wait_job(client, done["offsite"]["job"])
    assert copy["status"] == "success", copy["lines"]
    # a job of the workspace, of the queue, holding the machine's lock and no instance; never the destination's place
    job = client.app.state.jobs.get(done["offsite"]["job"])
    assert job.title == f"Off-site copy of acme.zip to {destinations.OF_THE_SERVER}"
    assert job.workspace == "acme" and job.instances == [] and job.notes["locks"] == [offsite.LOCK]
    assert job.source == offsite.SOURCE
    assert not [line for line in job.lines if SECRET in line or str(rclone["root"]) in line or "copies/odoo" in line]
    there = _uploads(rclone, client)
    assert sorted(p.name for p in there.iterdir()) == ["acme.zip.ocpf", "acme.zip.ocpf" + offsitefacts.FACTS]
    dest = destinations.load_destinations(settings.destinations_file)[NAME]
    facts = await offsitefacts.read(dest, f"{_server(client)}/acme", "acme.zip.ocpf")
    queue = client.app.state.offsite_queue
    assert (facts["machine"], facts["server"], facts["role"], facts["kind"], facts["file"]) == (
        queue.machine["id"], _server(client), "acme", offsite.UPLOADED, "acme.zip")
    assert facts["major"] == 20 and len(facts["sha256"]) == 64 and facts["size"] == done["size"]
    # the row: uploaded, here and there, its date at 30 days
    rows = (await client.get("/api/backups?wait=1", headers=ADMIN)).json()["rows"]
    row = next(r for r in rows if r.get("imported"))
    assert row["places"]["machine"]["present"] and [(p["destination"], p["state"]) for p in row["places"]["offsite"]] \
        == [(NAME, "present")]
    assert row["expires"][:10] == done["expires"][:10]
    # nothing to copy again; nothing new to look at
    assert queue.scan() == []
    assert len((await _watch(client))[1]) == before


async def test_without_a_default_it_stays_here_only(people, client, env, rclone, tmp_path):  # noqa: F811
    settings = env["settings"]
    # a destination of the workspace is never where an upload goes
    destinations.save_destinations(settings.destinations_file, {"ws-dest": _dest(rclone["root"], "ws-dest", "acme")})
    before = len((await _watch(client))[1])
    places = (await client.get("/api/imports/places", headers=ADMIN)).json()
    assert places["keep_days"] == 30 and places["offsite"] is None
    done = await _uploaded(client, tmp_path)
    assert done["offsite"] is None and done["keep_days"] == 30
    assert client.app.state.offsite_queue.scan() == []
    assert not (rclone["root"] / "copies").exists()
    row = next(r for r in (await client.get("/api/backups?wait=1", headers=ADMIN)).json()["rows"] if r.get("imported"))
    assert row["places"]["machine"]["present"] and row["places"]["offsite"] == []
    # an upload is not a backup of a production: no thing to look at
    assert len((await _watch(client))[1]) == before


async def test_a_workspaces_admin_never_reads_the_machines_destination(people, client, env, rclone, tmp_path):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    places = (await client.get("/api/imports/places", headers=basic("mario"))).json()
    assert places["offsite"] == {"destination": "", "hidden": True}
    done = await _uploaded(client, tmp_path, headers=post_as("mario"))
    assert done["offsite"]["destination"] == "" and done["offsite"]["job"]
    assert (await wait_job(client, done["offsite"]["job"]))["status"] == "success"
    # he reads the job (his workspace's), and the rows, without the name, the folder or the host of the destination
    seen = await client.get(f"/api/jobs/{done['offsite']['job']}", headers=basic("mario"))
    assert seen.status_code == 200
    data = (await client.get("/api/backups?wait=1", headers=basic("mario"))).text
    row = next(r for r in json.loads(data)["rows"] if r.get("imported"))
    assert [p["state"] for p in row["places"]["offsite"]] == ["present"]
    for text in (seen.text, data, json.dumps(done), json.dumps(places)):
        assert NAME not in text and SECRET not in text and str(rclone["root"]) not in text and "copies/odoo" not in text


async def test_thirty_days_here_and_off_site(people, client, env, rclone, tmp_path, monkeypatch):  # noqa: F811
    settings = env["settings"]
    _real_times(monkeypatch)
    _default(settings, _dest(rclone["root"]))
    queue = client.app.state.offsite_queue
    folder = settings.backup_dir / ".imports" / "acme"
    # a.zip uploaded 31 days ago; an upload named with the date of the backup it was made from, uploaded now
    for name in ("a.zip", "x_20200101_000000.zip"):
        done = await _uploaded(client, tmp_path, name=name)
        assert (await wait_job(client, done["offsite"]["job"]))["status"] == "success"
    there = _uploads(rclone, client)
    old = time.time() - 31 * 86400
    for path in (there / "a.zip.ocpf", there / ("a.zip.ocpf" + offsitefacts.FACTS)):
        os.utime(path, (old, old))
    # and another machine's copy in the same folder, older still: never deleted here
    other = there / "b.zip.ocpf"
    other.write_bytes(b"sealed")
    dest = destinations.load_destinations(settings.destinations_file)[NAME]
    await offsitefacts.put(_job(), dest, f"{_server(client)}/acme", "b.zip.ocpf",
                           {"machine": OTHER, "server": _server(client), "role": "acme", "file": "b.zip"})
    for path in (other, there / ("b.zip.ocpf" + offsitefacts.FACTS)):
        os.utime(path, (old - 86400, old - 86400))
    gone = await queue.expire_uploads()
    assert gone == [(NAME, f"{_server(client)}/acme", "a.zip.ocpf")]
    assert sorted(p.name for p in there.iterdir()) == sorted([
        "x_20200101_000000.zip.ocpf", "x_20200101_000000.zip.ocpf" + offsitefacts.FACTS,
        "b.zip.ocpf", "b.zip.ocpf" + offsitefacts.FACTS])
    # here: 8 days is kept (no longer 7), 31 deleted
    week, month = time.time() - 8 * 86400, time.time() - 31 * 86400
    os.utime(folder / "x_20200101_000000.zip", (week, week))
    os.utime(folder / "a.zip", (month, month))
    assert client.app.state.imports_swept() == ["acme/a.zip"]
    details = [e["detail"] for e in client.app.state.access_log.recent()]
    assert any("a.zip of workspace acme: deleted after 30 days" in d for d in details)


async def test_delete_takes_the_two_only_this_machines(people, client, env, rclone, tmp_path):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    queue = client.app.state.offsite_queue
    folder = settings.backup_dir / ".imports" / "acme"
    done = await _uploaded(client, tmp_path)
    assert (await wait_job(client, done["offsite"]["job"]))["status"] == "success"
    resp = await client.post("/api/workspaces/acme/imports/delete", headers=post_as("mario"), json={"file": "acme.zip"})
    assert resp.status_code == 200, resp.text
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success", job["lines"]
    assert not (folder / "acme.zip").exists() and not list(_uploads(rclone, client).iterdir())
    assert NAME not in json.dumps(job)
    details = [e["detail"] for e in client.app.state.access_log.recent()]
    assert any(d.startswith("uploaded acme/acme.zip") for d in details)
    # a copy of another machine under the same name: nothing deleted, the file here stays
    done = await _uploaded(client, tmp_path, name="b.zip")
    assert (await wait_job(client, done["offsite"]["job"]))["status"] == "success"
    dest = destinations.load_destinations(settings.destinations_file)[NAME]
    await offsitefacts.put(_job(), dest, f"{_server(client)}/acme", "b.zip.ocpf",
                           {"machine": OTHER, "server": _server(client), "role": "acme", "file": "b.zip"})
    queue.owners.clear()
    resp = await client.post("/api/workspaces/acme/imports/delete", headers=POST, json={"file": "b.zip"})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "failed" and "not of this machine" in job["error"]
    assert (folder / "b.zip").exists() and (_uploads(rclone, client) / "b.zip.ocpf").exists()
    # without a copy off site: deleted at once, as before
    os.unlink(_uploads(rclone, client) / "b.zip.ocpf")
    os.unlink(_uploads(rclone, client) / ("b.zip.ocpf" + offsitefacts.FACTS))
    destinations.save_destinations(settings.destinations_file, {})
    (folder / "c.zip").write_bytes(backup_zip(tmp_path / "c.zip").read_bytes())
    resp = await client.post("/api/workspaces/acme/imports/delete", headers=POST, json={"file": "c.zip"})
    assert resp.json() == {"deleted": "c.zip"}


async def test_a_machine_stopped_lists_its_uploads_and_one_is_restored_elsewhere(elsewhere, restoring):  # noqa: F811
    pair = elsewhere
    body = pair.backup
    # the machine's uploads folder: a tag of its id (the review of 6036e0b)
    UP = offsite.uploads_server(pair.machine_id)
    # another machine's uploads folder in the same destination, a workspace of the same name: never its rows
    pair.remote.put(pair.found["sftp-a"], OTHER, file="other.zip", folder=f"{offsite.uploads_server(OTHER)}/acme")
    pair.remote.put(pair.found["sftp-a"], pair.machine_id, file="acme.zip", content=body,
                    folder=f"{UP}/acme", facts_of={
                        "kind": offsite.UPLOADED, "odoo": "20.0", "major": 20, "database": "Acme_Prod",
                        "filestore": True, "dump": "zip", "unpacked": 4096, "extensions": [],
                        "modules": ["acme_private", "base", "web", "web_responsive"]})
    # one of a workspace the machine has not: no row
    pair.remote.put(pair.found["sftp-a"], pair.machine_id, file="z.zip", folder=f"{UP}/zeta")
    resp = await pair.get("/api/backups?link=lab4", headers={"Authorization": CENTRAL_POST["Authorization"]})
    rows = [r for r in resp.json()["rows"] if r.get("uploaded")]
    assert [(r["server"], r["role"], r["file"], r["kind"], r["workspace"]) for r in rows] == [
        (UP, "acme", "acme.zip", "uploaded", "acme")]
    record = pair.app.state.offsite_store.load("lab4")
    with pytest.raises(offsitestopped.Refused, match="not an instance"):
        await offsitestopped.facts_of(record, "sftp-a", UP, "zeta", "z.zip")
    dest, facts = await offsitestopped.facts_of(record, "sftp-a", UP, "acme", "acme.zip")
    assert facts["kind"] == offsite.UPLOADED and dest.name == "sftp-a"
    plan = await pair.get(plan_params(server=UP, role="acme", file="acme.zip"),
                          headers={"Authorization": CENTRAL_POST["Authorization"]})
    assert plan.status_code == 200, plan.text
    assert plan.json()["target"] == "recv" and plan.json()["plan"]["odoo"] == "20.0"
    made = await pair.post("/api/offsite-restore", headers=CENTRAL_POST, json={
        "link": "lab4", "destination": "sftp-a", "server": UP, "role": "acme", "file": "acme.zip",
        "target": "recv", "workspace": "acme", "name": "upl", "add_repositories": True, "allow_missing": True})
    assert made.status_code == 200, made.text
    job = await job_of(pair, made.json()["job"])
    assert job["status"] == "success", job
    assert pair.fetched[-1]["folder"] == f"{UP}/acme"
