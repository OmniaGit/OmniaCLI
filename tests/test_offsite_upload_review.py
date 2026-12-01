# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The review of 6036e0b (AD-016 slice 7, the uploads off site): a copy's job expires its own workspace's uploads only,
and every expiry is in the access log with its workspace; what the expiry's warning says hides the destination; each
machine has its own uploads folder (a tag of its id), so two machines with a workspace of the same name never write
over nor expire each other's upload; the hourly expiry waits while a job holds the copies' lock, lists only the uploads
folder and only of the destinations that had an upload, and deletes this machine's copies without facts after 30 days
too; a receipt that cannot be written never fails an upload; Delete when the destination does not answer deletes the
file here and leaves the copy to expire."""

import asyncio
import json
import os
import time

import pytest

pytest.importorskip("mcp")  # the restore code is MCP's restore_new_instance

from omniacli import destinations, offsite, offsitefacts, ops  # noqa: E402
from omniacli.jobs import JobFailed  # noqa: E402

from .test_app import POST, client, wait_job  # noqa: E402,F401 - the client fixture
from .test_destinations import rclone  # noqa: E402,F401 - the rclone fixture
from .test_from_backup import people, upload  # noqa: E402,F401 - the people fixture
from .test_mcp_restore import backup_zip, restoring  # noqa: E402,F401
from .test_offsite_facts import _job  # noqa: E402
from .test_offsite_queue import NAME, SECRET, _default, _dest  # noqa: E402

OTHER = "b" * 32
OLD = 31 * 86400


def _real_times(monkeypatch):
    monkeypatch.setenv("FAKE_RCLONE_REAL_MTIME", "1")
    monkeypatch.setattr(ops, "_ENV", {**ops._ENV, "FAKE_RCLONE_REAL_MTIME": "1"})


def _server(client):  # noqa: F811
    return client.app.state.offsite_queue.uploads_server()


def _there(rclone, server, ws="acme"):  # noqa: F811
    return rclone["root"] / "copies" / "odoo" / server / ws


def _age(*paths, seconds=OLD):
    when = time.time() - seconds
    for path in paths:
        os.utime(path, (when, when))


async def _uploaded(client, tmp_path, name, ws="acme", headers=POST):  # noqa: F811
    resp = await upload(client, ws, name, backup_zip(tmp_path / name).read_bytes(), headers=headers)
    assert resp.status_code == 200, resp.text
    done = resp.json()
    if done.get("offsite"):
        copy = await wait_job(client, done["offsite"]["job"])
        assert copy["status"] == "success", copy["lines"]
        done["copy"] = copy
    return done


def _logged(client, text):  # noqa: F811
    return [e for e in client.app.state.access_log.recent() if text in str(e.get("detail"))]


async def test_a_copy_expires_its_own_workspace_only_and_each_expiry_is_in_the_access_log(
        people, client, env, rclone, tmp_path, monkeypatch):  # noqa: F811
    _real_times(monkeypatch)
    _default(env["settings"], _dest(rclone["root"]))
    server = _server(client)
    await _uploaded(client, tmp_path, "beta-old.zip", ws="beta")
    await _uploaded(client, tmp_path, "acme-old.zip")
    beta, acme = _there(rclone, server, "beta"), _there(rclone, server, "acme")
    _age(beta / "beta-old.zip.ocpf", beta / ("beta-old.zip.ocpf" + offsitefacts.FACTS))
    _age(acme / "acme-old.zip.ocpf", acme / ("acme-old.zip.ocpf" + offsitefacts.FACTS))
    # acme's copy job: acme's old upload goes, beta's stays and is never named there
    done = await _uploaded(client, tmp_path, "acme-new.zip")
    lines = "\n".join(done["copy"]["lines"])
    assert "acme-old.zip.ocpf" in lines and "beta-old" not in lines
    assert not (acme / "acme-old.zip.ocpf").exists() and (beta / "beta-old.zip.ocpf").exists()
    [entry] = _logged(client, "acme-old.zip of workspace acme: its copy")
    assert entry["workspace"] == "acme" and NAME not in entry["detail"]
    # the hourly sweep takes beta's, in the access log with beta
    assert await client.app.state.offsite_queue.expire_uploads() == [(NAME, f"{server}/beta", "beta-old.zip.ocpf")]
    [entry] = _logged(client, "beta-old.zip of workspace beta: its copy")
    assert entry["workspace"] == "beta"


async def test_the_warning_of_the_expiry_says_no_place_of_the_destination(
        people, client, env, rclone, tmp_path, monkeypatch):  # noqa: F811
    _default(env["settings"], _dest(rclone["root"]))
    where = str(rclone["root"])

    async def fails(dest, under=""):
        raise JobFailed(f"rclone lsjson on {dest.name}: dial tcp {where}/copies/odoo: connect refused for u")
    # (the copy itself lists nothing: only the expiry after it does)
    monkeypatch.setattr(offsite, "list_all", fails)
    monkeypatch.setattr(offsite, "list_under", fails, raising=False)
    done = await _uploaded(client, tmp_path, "acme.zip")
    said = json.dumps(done["copy"])
    assert "were not looked for" in said
    assert NAME not in said and where not in said and "copies/odoo" not in said


async def test_each_machine_has_its_own_uploads_folder(people, client, env, rclone, tmp_path, monkeypatch):  # noqa: F811
    _real_times(monkeypatch)
    _default(env["settings"], _dest(rclone["root"]))
    queue = client.app.state.offsite_queue
    server = _server(client)
    assert offsite.UPLOADS_SERVER.fullmatch(server) and server == offsite.uploads_server(queue.machine["id"])
    assert queue.machine["id"] not in server
    # another machine with a workspace acme, the same destination, an upload of the same name, old
    theirs = _there(rclone, offsite.uploads_server(OTHER))
    theirs.mkdir(parents=True)
    (theirs / "acme.zip.ocpf").write_bytes(b"sealed")
    dest = destinations.load_destinations(env["settings"].destinations_file)[NAME]
    await offsitefacts.put(_job(), dest, f"{offsite.uploads_server(OTHER)}/acme", "acme.zip.ocpf",
                           {"machine": OTHER, "server": offsite.uploads_server(OTHER), "role": "acme",
                            "file": "acme.zip"})
    _age(*theirs.iterdir())
    before = (theirs / "acme.zip.ocpf").read_bytes()
    await _uploaded(client, tmp_path, "acme.zip")
    assert (_there(rclone, server) / "acme.zip.ocpf").is_file()
    # never written over, never expired, never deleted by Delete
    await queue.expire_uploads()
    resp = await client.post("/api/workspaces/acme/imports/delete", headers=POST, json={"file": "acme.zip"})
    assert (await wait_job(client, resp.json()["job"]))["status"] == "success"
    assert (theirs / "acme.zip.ocpf").read_bytes() == before
    assert not (_there(rclone, server) / "acme.zip.ocpf").exists()


async def test_the_hourly_expiry_waits_while_a_job_holds_the_copies_lock(
        people, client, env, rclone, tmp_path, monkeypatch):  # noqa: F811
    _real_times(monkeypatch)
    _default(env["settings"], _dest(rclone["root"]))
    queue = client.app.state.offsite_queue
    await _uploaded(client, tmp_path, "acme.zip")
    there = _there(rclone, _server(client))
    _age(*there.iterdir())
    hold = asyncio.Event()

    async def holding(job):
        await hold.wait()
    job = client.app.state.jobs.submit("a copy", [], "test", holding, locks=[offsite.LOCK])
    for _ in range(50):
        if client.app.state.jobs.get(job.id).status == "running":
            break
        await asyncio.sleep(0.02)
    assert await queue.expire_uploads() == [] and (there / "acme.zip.ocpf").exists()
    hold.set()
    assert (await wait_job(client, job.id))["status"] == "success"
    assert len(await queue.expire_uploads()) == 1 and not (there / "acme.zip.ocpf").exists()


async def test_the_hourly_expiry_lists_only_the_uploads_folder_of_the_destinations_that_had_one(
        people, client, env, rclone, tmp_path, monkeypatch):  # noqa: F811
    _real_times(monkeypatch)
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    # a destination of the machine no upload ever went to
    found = destinations.load_destinations(settings.destinations_file)
    found["never"] = _dest(rclone["root"], "never")
    destinations.save_destinations(settings.destinations_file, found)
    await _uploaded(client, tmp_path, "acme.zip")
    before = len(rclone["asked"]())
    await client.app.state.offsite_queue.expire_uploads()
    listed = [c["args"] for c in rclone["asked"]()[before:] if c["args"][0] == "lsjson"]
    assert listed and all(a[-1].endswith(_server(client)) for a in listed), listed


async def test_a_receipt_that_cannot_be_written_never_fails_the_upload(
        people, client, env, rclone, tmp_path, monkeypatch):  # noqa: F811
    _default(env["settings"], _dest(rclone["root"]))

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(offsite, "upload_kept", full)
    resp = await upload(client, "acme", "acme.zip", backup_zip(tmp_path / "acme.zip").read_bytes())
    assert resp.status_code == 200, resp.text
    assert resp.json()["offsite"] is None
    assert (env["settings"].backup_dir / ".imports" / "acme" / "acme.zip").is_file()


async def test_a_copy_without_facts_after_thirty_days_goes(people, client, env, rclone, tmp_path, monkeypatch):  # noqa: F811
    _real_times(monkeypatch)
    _default(env["settings"], _dest(rclone["root"]))
    await _uploaded(client, tmp_path, "acme.zip")
    there = _there(rclone, _server(client))
    # an upload interrupted in this machine's folder: a copy without its facts, 31 days old; and a recent one
    (there / "cut.zip.ocpf").write_bytes(b"half")
    (there / "fresh.zip.ocpf").write_bytes(b"half")
    _age(there / "cut.zip.ocpf")
    gone = await client.app.state.offsite_queue.expire_uploads()
    assert gone == [(NAME, f"{_server(client)}/acme", "cut.zip.ocpf")]
    assert (there / "fresh.zip.ocpf").exists() and (there / "acme.zip.ocpf").exists()


async def test_delete_when_the_destination_does_not_answer(people, client, env, rclone, tmp_path):  # noqa: F811
    _default(env["settings"], _dest(rclone["root"]))
    await _uploaded(client, tmp_path, "acme.zip")
    there = _there(rclone, _server(client)) / "acme.zip.ocpf"
    away = rclone["root"].with_name("remote-away")
    rclone["root"].rename(away)
    try:
        resp = await client.post("/api/workspaces/acme/imports/delete", headers=POST, json={"file": "acme.zip"})
        job = await wait_job(client, resp.json()["job"])
    finally:
        away.rename(rclone["root"])
    # the file here goes as asked; the copy there stays, to expire by itself; the job says so, without the place
    assert job["status"] == "success", job
    assert not (env["settings"].backup_dir / ".imports" / "acme" / "acme.zip").exists() and there.exists()
    said = json.dumps(job)
    assert "deleted by itself 30 days after it was copied" in said
    assert NAME not in said and str(rclone["root"]) not in said and SECRET not in said
