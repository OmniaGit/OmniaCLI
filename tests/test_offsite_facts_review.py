# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 3 after its review (26437e6): Delete with the box is a job that checks whose every copy is before
deleting any and writes each deletion in the access log as it happens; another machine's copies are never rows of
this machine (whose each copy is read once in the background and kept on the disk); a destination that answers with
an error is not «only on the machine»; the machine's id is never replaced; facts are bound to their copy."""

import json

import pytest

from omniacli import backupcheck, destinations, offsite, offsitefacts
from omniacli.jobs import Job, JobFailed, JobManager

from .test_app import AUTH, POST, client, wait_job  # noqa: F401 - the client fixture
from .test_destinations import rclone  # noqa: F401 - the rclone fixture
from .test_offsite_facts import OTHER, _backup_now, _copy_of, _rows
from .test_offsite_queue import NAME, _default, _dest, _there

FOLDER = "srv/production"


def _job():
    return Job(id="t", title="t", instances=[], source="s")


def _both(settings, rclone, backup):  # noqa: F811
    """NAME (the default) and «second», which the receipt of backup names: two destinations the instance uses."""
    first, second = _dest(rclone["root"]), _dest(rclone["root"] / "second", name="second")
    (rclone["root"] / "second").mkdir()
    destinations.save_destinations(settings.destinations_file, {NAME: first, "second": second})
    choices = destinations.load_choices(settings.destinations_file)
    choices.default, choices.default_since = NAME, "2000-01-01T00:00:00"
    destinations.save_choices(settings.destinations_file, choices)
    return first, second


async def test_delete_with_the_box_checks_every_copy_first(client, env, rclone):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    job, _ = await _backup_now(client)
    folder = settings.backup_dir / "srv" / "production"
    [backup] = [p.name for p in folder.glob("*.zip")]
    first, second = _both(settings, rclone, backup)
    # the default has this machine's copy (the queue made it); «second», named by the receipt, another machine's
    there_second = rclone["root"] / "second" / "copies" / "odoo" / "srv" / "production"
    await _copy_of(second, backup, OTHER, there_second)
    offsite.write_receipt(folder, backup, "second", copied="2026-11-01T00:00:00")
    resp = await client.post("/api/servers/srv/production/backups/delete", headers=POST,
                             json={"file": backup, "offsite": True})
    assert resp.status_code == 200, resp.text
    done = await wait_job(client, resp.json()["job"])
    # nothing deleted anywhere: not this machine's copy, not the other's, not the file here
    assert done["status"] == "failed" and "second" in done["error"] and "nothing deleted" in done["error"]
    assert (_there(rclone) / (backup + destinations.SUFFIX)).is_file()
    assert (there_second / (backup + destinations.SUFFIX)).is_file() and (folder / backup).is_file()
    assert "delete off-site copy" not in (settings.logs_dir / "access.jsonl").read_text()


async def test_each_deletion_is_in_the_access_log_as_it_happens(client, env, rclone, monkeypatch):  # noqa: F811
    """The copy deleted and its facts not (the line dropped between the two): the access log has the deletion, the
    job says it, and the backup here is deleted after."""
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    await _backup_now(client)
    folder = settings.backup_dir / "srv" / "production"
    [backup] = [p.name for p in folder.glob("*.zip")]
    real = destinations.rclone

    async def dropped(dest, *args, **kwargs):
        if args[0] == "deletefile" and args[-1].endswith(offsitefacts.FACTS):
            raise JobFailed("the line dropped")
        return await real(dest, *args, **kwargs)
    monkeypatch.setattr(destinations, "rclone", dropped)
    resp = await client.post("/api/servers/srv/production/backups/delete", headers=POST,
                             json={"file": backup, "offsite": True})
    done = await wait_job(client, resp.json()["job"])
    assert done["status"] == "success" and done["result"]["offsite"] == [NAME], done["lines"]
    assert any("its facts not" in w for w in done["result"]["warnings"])
    assert not (_there(rclone) / (backup + destinations.SUFFIX)).exists() and not (folder / backup).exists()
    log = [json.loads(line) for line in (settings.logs_dir / "access.jsonl").read_text().splitlines()]
    said = [e for e in log if e.get("event") == "delete off-site copy" or "delete off-site copy" in json.dumps(e)]
    assert len(said) == 1 and f"{FOLDER}/{backup} in {NAME}" in json.dumps(said[0])
    # facts without their copy are no copy: no row, no pill
    data = await _rows(client)
    assert backup not in {r.get("file") for r in data["rows"]}


async def test_another_machines_copy_is_never_a_row_of_this_one(client, env, rclone):  # noqa: F811
    """Copies with facts, only off site, not named by a receipt here: whose they are is read once in the background
    listing and kept on the disk; another machine's never a row, this machine's (made before it lost its file) is."""
    settings = env["settings"]
    dest = _dest(rclone["root"])
    _default(settings, dest)
    queue = client.app.state.offsite_queue
    there = _there(rclone)
    theirs, ours = "DB_production_20261128_030000.zip", "DB_production_20261127_020000.zip"
    await _copy_of(dest, theirs, OTHER, there)
    await _copy_of(dest, ours, queue.machine["id"], there)
    data = await _rows(client)
    files = {r.get("file"): r for r in data["rows"] if r.get("file")}
    assert theirs not in files
    assert ours in files and files[ours]["here"] is False
    # kept on the disk: a restart knows them without reading their facts again
    again = offsite.OffsiteQueue(settings, JobManager(env["tmp"] / "jobs-again"), lambda key: None)
    assert again.known_owner(dest, FOLDER, theirs + destinations.SUFFIX) == OTHER
    assert again.known_owner(dest, FOLDER, ours + destinations.SUFFIX) == queue.machine["id"]
    assert oct(queue.owners_file.stat().st_mode & 0o777) == "0o600"
    # until read: «being read», not a row
    queue.owners.clear()
    listed = {NAME: queue.listings.current(dest)}
    places = queue.places_of(settings.instance("srv", "production"), {NAME: dest}, listed)
    assert {p["state"] for p in places[theirs]} == {"unknown"}


async def test_a_destination_in_error_is_not_only_on_the_machine(client, env, rclone):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    await _backup_now(client)
    # the destination answers with an error now (its host gone): the copy is not known to be gone
    _default(settings, _dest(rclone["root"] / "gone"), since="2000-01-01T00:00:00")
    data = await _rows(client)
    [row] = [r for r in data["rows"] if r.get("file")]
    assert [d["state"] for d in data["destinations"]] == ["error"]
    assert [p["state"] for p in row["places"]["offsite"]] == ["unknown"] and row["places"]["pending"]


async def test_the_machines_id_is_never_replaced(env, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    path = state / offsitefacts.IDENTITY
    path.write_text("{not json")
    with pytest.raises(offsitefacts.IdentityError):
        offsitefacts.identity(state)
    assert path.read_text() == "{not json"
    path.write_text(json.dumps({"id": "nope"}))
    with pytest.raises(offsitefacts.IdentityError):
        offsitefacts.identity(state)
    # a queue with it: no copy, no rotation, nothing of anyone deleted
    settings = env["settings"]
    (settings.jobs_dir.parent / offsitefacts.IDENTITY).write_text("{broken")
    queue = offsite.OffsiteQueue(settings, JobManager(env["tmp"] / "jobs-broken"), lambda key: None)
    assert queue.identity_error and not queue.mine(offsite.LEGACY) and not queue.mine("")
    with pytest.raises(JobFailed, match="id cannot be read"):
        await queue.rotate_in(_job(), settings.instance("srv", "production"), _dest(tmp_path))
    assert (settings.jobs_dir.parent / offsitefacts.IDENTITY).read_text() == "{broken"
    # ids of before, taken by hand: their copies are this machine's
    (settings.jobs_dir.parent / offsitefacts.IDENTITY).write_text(json.dumps(
        {"id": "a" * 32, "facts_since": "2026-11-30T00:00:00", "also": [OTHER, "bad"]}))
    queue = offsite.OffsiteQueue(settings, JobManager(env["tmp"] / "jobs-also"), lambda key: None)
    assert queue.mine(OTHER) and queue.mine("a" * 32) and not queue.mine("c" * 32)


async def test_facts_are_bound_to_their_copy(client, env, rclone):  # noqa: F811
    """The facts of one copy beside another (moved, copied by hand) are not its facts: never this machine's, never
    brought back."""
    settings = env["settings"]
    dest = _dest(rclone["root"])
    _default(settings, dest)
    queue = client.app.state.offsite_queue
    there = _there(rclone)
    real, moved = "DB_production_20261126_020000.zip", "DB_production_20261125_020000.zip"
    await _copy_of(dest, real, queue.machine["id"], there)
    (there / (moved + destinations.SUFFIX)).write_bytes(b"sealed")
    (there / (moved + destinations.SUFFIX + offsitefacts.FACTS)).write_bytes(
        (there / (real + destinations.SUFFIX + offsitefacts.FACTS)).read_bytes())
    with pytest.raises(offsitefacts.Unreadable, match="not its facts"):
        await offsitefacts.read(dest, FOLDER, moved + destinations.SUFFIX)
    assert await queue.owner(dest, FOLDER, moved + destinations.SUFFIX, True) == offsite.UNREADABLE
    assert (await offsitefacts.read(dest, FOLDER, real + destinations.SUFFIX))["file"] == real
    # a folder of another instance: not its facts either
    elsewhere = rclone["root"] / "copies" / "odoo" / "srv" / "test"
    elsewhere.mkdir(parents=True)
    (elsewhere / (real + destinations.SUFFIX + offsitefacts.FACTS)).write_bytes(
        (there / (real + destinations.SUFFIX + offsitefacts.FACTS)).read_bytes())
    with pytest.raises(offsitefacts.Unreadable):
        await offsitefacts.read(dest, "srv/test", real + destinations.SUFFIX)
    queue.owners.clear()
    resp = await client.post("/api/servers/srv/production/remote-backups/fetch", headers=POST,
                             json={"file": moved, "destination": NAME})
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "failed" and "not its facts" in job["error"]
    assert not (settings.backup_dir / "srv" / "production" / moved).exists()
    assert backupcheck.load(settings.backup_dir / "srv" / "production").get(moved) is None


def test_the_automatic_archives_are_one_constant():
    # Carlo, 01/12/2026: the automatic archives rotate off site as the other automatic backups; the archives and the
    # backups made by hand never
    assert offsite.ROTATE_AUTOMATIC_ARCHIVES is True
    assert offsite.rotation_kind("scheduled_archive_DB_20261101_020000.zip") == offsite.AUTOMATIC
    assert offsite.rotation_kind("scheduled_DB_20261101_020000.zip") == offsite.AUTOMATIC
    assert offsite.rotation_kind("archive_DB_20261101_020000.zip") == offsite.BY_HAND
    assert offsite.rotation_kind("DB_20261101_020000.zip") == offsite.BY_HAND
