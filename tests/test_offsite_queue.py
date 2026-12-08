# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 2, «La coda»: every backup of a production made here is copied off site by a job of its own under the
machine's lock (offsite.LOCK), started at the end of the job that made it and by a round; the copy never holds the
instance (an update with a backup before ends while its copy runs); its receipt beside the SHA-256; the space checked
first; the rotation there by kind (automatic by the instance's rotation, the last 3 of before an update, by hand and
archives never deleted, Carlo 25/11/2026); no destination: a warning in the job and one thing to look at, never a
mail; a copy that fails: one thing to look at for the streak and «If it fails, tell» once; the schedule's row takes
the copy's outcome; no secret of a destination in a job, a receipt, the map or the bell; a workspace's people never
read the machine's destination."""

import asyncio
import datetime
import json
import os
import time

from omniacli import backupcheck, destinations, notify, offsite, ops, pullcrypto

from .test_app import AUTH, POST, client, wait_job  # noqa: F401 - the client fixture
from .test_destinations import rclone  # noqa: F401 - the rclone fixture
from .test_workspaces import basic, workspaces  # noqa: F401 - the workspaces fixture

SECRET = "Queue-Secret-pw-93"
NAME = "vault-provider"


def _dest(root, name=NAME, workspace=""):
    return destinations.parse_destination(name, {
        "kind": "sftp", "path": "copies/odoo", "workspace": workspace,
        "settings": {"host": str(root), "user": "u", "pass": SECRET}, "key": pullcrypto.new_key()})


def _default(settings, dest, since=""):
    destinations.save_destinations(settings.destinations_file, {dest.name: dest})
    choices = destinations.load_choices(settings.destinations_file)
    choices.default, choices.default_since = dest.name, since or destinations.now()
    destinations.save_choices(settings.destinations_file, choices)


def _there(rclone, name=NAME):  # noqa: F811
    return rclone["root"] / "copies" / "odoo" / "srv" / "production"


async def _backup_now(client):  # noqa: F811
    resp = await client.post("/servers/srv/production/backup", headers=POST, data={})
    assert resp.status_code in (200, 303), resp.text
    found = [j for j in client.app.state.jobs.recent(20) if j.title.startswith("Backup") and "srv/production" in j.instances]
    return await wait_job(client, found[0].id)


async def _watch(client, headers=None):  # noqa: F811
    data = (await client.get("/api/map?part=all", headers=headers or {"Authorization": AUTH})).json()
    return data, data["verdict"]["watch"]


async def test_every_backup_of_a_production_is_copied_by_a_job_of_its_own(client, env, rclone):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    job = await _backup_now(client)
    assert job["status"] == "success", job["lines"]
    [copy_id] = job["result"]["offsite_jobs"]
    copy = await wait_job(client, copy_id)
    assert copy["status"] == "success", copy["lines"]
    assert copy["title"].startswith("Off-site copy of ") and copy["title"].endswith(f" to {NAME}")
    assert copy["instances"] == ["srv/production"] and copy["source"] == offsite.SOURCE
    [made] = [p for p in (settings.backup_dir / "srv" / "production").iterdir() if p.suffix == ".zip"]
    assert sorted(p.name for p in _there(rclone).iterdir()) == [made.name + destinations.SUFFIX,
                                                                made.name + destinations.SUFFIX + ".facts"]
    # the receipt beside its SHA-256: made here, copied there
    entry = backupcheck.load(made.parent)[made.name]
    assert entry["here"] and entry["sha256"] and entry["offsite"][NAME]["copied"] and not entry["offsite"][NAME]["error"]
    # nothing to copy any more: the round starts none, the end of another job neither
    assert client.app.state.offsite_queue.scan() == []
    # the test (its backups are not copied, D-N3) and a zip brought from a link (no receipt of this machine)
    await client.post("/servers/srv/test/backup", headers=POST, data={})
    test_job = await wait_job(client, next(j.id for j in client.app.state.jobs.recent(5) if "srv/test" in j.instances))
    assert "offsite_jobs" not in test_job["result"] and not test_job["result"].get("warnings")
    (made.parent / "omnia_DB_20261120_030000.zip").write_bytes(b"from a link")
    assert client.app.state.offsite_queue.scan() == []


async def test_the_copy_never_holds_the_instance(client, env, rclone, monkeypatch):  # noqa: F811
    """An update with a backup before starts and ends while the copy of that backup runs (AD-016 constraint 2): its
    time with the copy running is not its time without plus the copy's (a margin for a slow machine)."""
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    jobs = client.app.state.jobs
    instance = settings.instance("srv", "production")
    folder = settings.backup_dir / "srv" / "production"

    async def update(job):
        await ops.backup_before_update(job, instance, folder, always=True)
        await asyncio.sleep(0.3)  # the update itself

    async def timed():
        started = time.monotonic()
        job = jobs.submit("Update srv/production", ["srv/production"], "test", update)
        done = await wait_job(client, job.id)
        return done, time.monotonic() - started

    # without a copy: no destination yet for it (born before its since)
    _default(settings, _dest(rclone["root"]), since="2999-01-01T00:00:00")
    first, without = await timed()
    assert first["status"] == "success" and "offsite_jobs" not in first["result"]
    # with: rclone takes 3 s for every copy
    _default(settings, _dest(rclone["root"]))
    monkeypatch.setattr(ops, "_ENV", {**ops._ENV, "FAKE_RCLONE_SLEEP": "3"})
    script = (rclone["root"].parent / "bin" / "rclone")
    script.write_text(script.read_text().replace(
        'if args[0] == "obscure":',
        'if args[0] == "copyto" and os.environ.get("FAKE_RCLONE_SLEEP"):\n'
        '    import time; time.sleep(float(os.environ["FAKE_RCLONE_SLEEP"]))\n'
        'if args[0] == "obscure":', 1))
    second, _ = await timed()
    [copy_id] = second["result"]["offsite_jobs"]
    # the next update starts while the copy runs, and ends before it (a second later: a backup's name has its second)
    await asyncio.sleep(1.05)
    third, with_copy = await timed()
    copy = jobs.get(copy_id)
    assert third["status"] == "success" and copy.status == "running", copy.lines
    assert not jobs.is_busy("srv/production") and jobs.running_on("srv/production") is None
    # the copy sleeps 3 s and started over a second ago: an update that waited for it would take nearly 2 s more.
    # A bound of +10% failed on a shared CI runner with nothing held (0.33 s vs 1.10 s, 08/12/2026, the rerun green)
    assert with_copy < without + 1.5, (without, with_copy)
    # its own copy waits for the one before: one at a time on the machine
    [next_copy] = third["result"]["offsite_jobs"]
    assert jobs.get(next_copy).status == "queued"
    assert (await wait_job(client, copy_id))["status"] == "success"
    assert (await wait_job(client, next_copy))["status"] == "success"


async def test_no_destination_is_a_warning_and_one_thing_to_look_at(client, env, monkeypatch):  # noqa: F811
    told = []

    async def send(*args, **kwargs):
        told.append(args)
        return []
    monkeypatch.setattr(notify, "send", send)
    resp = await client.post("/api/servers/srv/production/backup-schedule", headers=POST,
                             json={"enabled": True, "time": "02:30", "daily": 7, "weekly": 4, "monthly": 12,
                                   "notify": ["ops@acme.it"]})
    assert resp.status_code == 200, resp.text
    _, watch = await _watch(client)
    assert not [w for w in watch if w["kind"].startswith("offsite")]
    for _ in range(2):
        resp = await client.post("/api/schedules/backup.srv.production/run", headers=POST)
        job = await wait_job(client, resp.json()["job"])
        # never refused: the backup is made, the job ends with a warning
        assert job["status"] == "success" and job["outcome"] == "warned", job["lines"]
        assert any("No off-site copy: srv/production has no destination" in w for w in job["result"]["warnings"])
    _, watch = await _watch(client)
    # one thing for the production, whatever the nights; not a job each night; no mail
    assert [w["kind"] for w in watch] == ["offsite_none"], watch
    assert "the backups stay on the machine only" in watch[0]["text"] and not told
    client.app.state.bell_cache.clear()
    bell = (await client.get("/api/bell", headers={"Authorization": AUTH})).json()
    assert [i["kind"] for i in bell["items"]] == ["offsite_none"]


async def test_a_destination_that_fails(client, env, rclone, monkeypatch):  # noqa: F811
    """The backup succeeds; its copy fails; one thing to look at for the streak, «If it fails, tell» once; tried again
    by a round after RETRY_AFTER, at most TRIES times; the destination back, the next copy clears it."""
    settings = env["settings"]
    told = []

    async def send(options, recipients, subject, text, **kwargs):
        told.append(subject)
        return []
    monkeypatch.setattr(notify, "send", send)
    resp = await client.post("/api/servers/srv/production/backup-schedule", headers=POST,
                             json={"enabled": True, "time": "02:30", "daily": 7, "weekly": 4, "monthly": 12,
                                   "notify": ["ops@acme.it"]})
    assert resp.status_code == 200
    _default(settings, _dest(rclone["root"] / "stopped"))
    keys = set()
    for night in range(2):
        resp = await client.post("/api/schedules/backup.srv.production/run", headers=POST)
        job = await wait_job(client, resp.json()["job"])
        assert job["status"] == "success" and not job["result"].get("warnings"), job["lines"]
        copy = await wait_job(client, job["result"]["offsite_jobs"][0])
        assert copy["status"] == "failed" and "no such host" in copy["error"]
        _, watch = await _watch(client)
        kinds = [w["kind"] for w in watch]
        # the run's row failed for its copy: the copy's thing says it, not «the automatic backup failed» too
        assert kinds == ["offsite_failed"], watch
        keys.add((watch[0]["since"], watch[0]["page"] is not None))
        await asyncio.sleep(1.1)
    # (the two backups of the same day: the rotation here kept the newest, the streak is not in its receipt)
    assert len(keys) == 1 and len(told) == 1 and "off-site copy failed" in told[0]
    # a round now tries none (tried less than RETRY_AFTER ago); later, each at most TRIES times
    queue = client.app.state.offsite_queue
    instance = settings.instance("srv", "production")
    assert queue.pending(instance)[1] == []
    later = datetime.datetime.now() + datetime.timedelta(seconds=offsite.RETRY_AFTER + 1)
    assert len(queue.pending(instance, now=later)[1]) == 1
    folder = settings.backup_dir / "srv" / "production"
    for name in list(offsite.made_here(folder)):
        offsite.write_receipt(folder, name, NAME, tries=offsite.TRIES)
    assert queue.pending(instance, now=later)[1] == []
    # back: the next backup's copy comes, and the thing to look at goes
    _default(settings, _dest(rclone["root"]), since="2000-01-01T00:00:00")
    resp = await client.post("/api/schedules/backup.srv.production/run", headers=POST)
    job = await wait_job(client, resp.json()["job"])
    assert (await wait_job(client, job["result"]["offsite_jobs"][0]))["status"] == "success"
    _, watch = await _watch(client)
    assert not [w for w in watch if w["kind"].startswith(("offsite", "backup"))], watch
    assert len(told) == 1


async def test_the_space_is_checked_first(client, env, rclone, monkeypatch):  # noqa: F811
    _default(env["settings"], _dest(rclone["root"]))
    monkeypatch.setattr(offsite, "SPACE_MARGIN", 1 << 60)
    job = await _backup_now(client)
    copy = await wait_job(client, job["result"]["offsite_jobs"][0])
    assert copy["status"] == "failed" and "Not enough space on the disk of the backups" in copy["error"]
    assert not _there(rclone).exists()
    assert not [c for c in rclone["asked"]() if c["args"][0] == "copyto"]


async def test_the_rotation_there_by_kind(client, env, rclone):  # noqa: F811
    """Automatic: the instance's rotation; before an update, by hand and archives: not deleted in this slice (the
    last 3 before an update wait for the facts of slice 3, by hand and archives never, Carlo 25/11/2026)."""
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    there = _there(rclone)
    there.mkdir(parents=True)
    old = datetime.datetime(2026, 1, 1, 2, 0)
    names = []
    for day in range(40):
        stamp = (old + datetime.timedelta(days=day)).strftime("%Y%m%d_%H%M%S")
        names += [f"scheduled_DB_production_{stamp}.zip", f"pre-update_DB_production_{stamp}.zip",
                  f"DB_production_{stamp}.zip", f"archive_DB_production_{stamp}.zip"]
    for name in names:
        (there / (name + destinations.SUFFIX)).write_bytes(b"x")
    resp = await client.post("/api/servers/srv/production/backup-schedule", headers=POST,
                             json={"enabled": True, "time": "02:30", "daily": 3, "weekly": 2, "monthly": 1})
    assert resp.status_code == 200
    resp = await client.post("/api/schedules/backup.srv.production/run", headers=POST)
    job = await wait_job(client, resp.json()["job"])
    assert (await wait_job(client, job["result"]["offsite_jobs"][0]))["status"] == "success"
    left = sorted(p.name for p in there.iterdir() if p.name.endswith(destinations.SUFFIX))

    def count(prefix):
        return len([n for n in left if n.startswith(prefix)])
    # today's and the old ones by the rotation (3 days, 2 weeks, 1 month): at most 6, at least the new one
    assert 1 <= count("scheduled_") <= 6 and count("scheduled_") < 41
    # (slice 3: the copies of before the facts are this machine's) the last 3 before an update
    assert count("pre-update_") == 3
    assert count("DB_production_") == 40 and count("archive_") == 40


async def test_the_round_takes_what_the_end_of_a_job_did_not(client, env, rclone):  # noqa: F811
    """A copy lost to a stop of OmniaCLI (tried, never copied nor failed) is taken by the round; a backup born before
    its destination's since is not («from the next backup», D2)."""
    settings = env["settings"]
    folder = settings.backup_dir / "srv" / "production"
    folder.mkdir(parents=True)
    before, lost = folder / "DB_production_20261101_020000.zip", folder / "DB_production_20261102_020000.zip"
    for path in (before, lost):
        path.write_bytes(b"zip")
        await backupcheck.record(path)
    os.utime(before, (time.time() - 7200, time.time() - 7200))
    _default(settings, _dest(rclone["root"]), since=(datetime.datetime.now() - datetime.timedelta(hours=1))
             .isoformat(timespec="seconds"))
    offsite.write_receipt(folder, lost.name, NAME, tried=destinations.now(), job="interrupted-one")
    started = client.app.state.offsite_queue.scan()
    assert [j.result["offsite_copy"] for j in started] == [lost.name]
    assert (await wait_job(client, started[0].id))["status"] == "success"
    assert [p.name for p in _there(rclone).glob("*.ocpf")] == [lost.name + destinations.SUFFIX]
    # a staging's production folder is never read: none
    assert client.app.state.offsite_queue.scan() == []


async def test_no_secret_and_no_name_of_the_machine_for_a_workspace(workspaces, client, env, rclone):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"] / "stopped"))
    job = await _backup_now(client)
    copy = await wait_job(client, job["result"]["offsite_jobs"][0])
    assert copy["status"] == "failed"
    # mario, admin of acme (its workspace holds srv): the map, the bell, the jobs
    data, watch = await _watch(client, basic("mario"))
    assert [w["kind"] for w in watch] == ["offsite_failed"]
    client.app.state.bell_cache.clear()
    bell = (await client.get("/api/bell", headers=basic("mario"))).text
    raws = [json.dumps(data), bell, *[(await client.get(f"/api/jobs/{j}", headers=basic("mario"))).text
                                      for j in (job["id"], copy["id"])]]
    for raw in raws:
        assert NAME not in raw and "copies/odoo" not in raw and SECRET not in raw, raw[:300]
    # the admin's: no secret anywhere either (jobs, receipts, map, bell)
    data, _ = await _watch(client)
    client.app.state.bell_cache.clear()
    texts = [json.dumps(data), (await client.get("/api/bell", headers={"Authorization": AUTH})).text,
             (settings.backup_dir / "srv" / "production" / backupcheck.INDEX).read_text(),
             *[json.dumps(client.app.state.jobs.get(j).lines) for j in (job["id"], copy["id"])]]
    for text in texts:
        assert SECRET not in text and destinations.load_destinations(settings.destinations_file)[NAME].key not in text


def test_the_kinds_of_backup():
    assert offsite.kind_of("scheduled_DB_20261101_020000.zip") == offsite.AUTOMATIC
    assert offsite.kind_of("pre-update_DB_20261101_020000.zip") == offsite.PRE_UPDATE
    assert offsite.kind_of("DB_20261101_020000.zip") == offsite.kind_of("archive_DB_x.zip") == offsite.BY_HAND


def test_a_streak_keeps_its_moment(tmp_path):
    """The streak is beside the receipts: a backup rotated away here does not end it nor make it new."""
    assert offsite.failing(tmp_path, "d") is None
    since = offsite.failed(tmp_path, "d", "down", "j1")["since"]
    assert offsite.failed(tmp_path, "d", "still down", "j2") == {"since": since, "error": "still down", "job": "j2",
                                                                 "told": False}
    offsite.told(tmp_path, "d")
    assert offsite.failing(tmp_path, "d") == {"since": since, "error": "still down", "job": "j2", "told": True}
    assert oct((tmp_path / offsite.STREAKS).stat().st_mode & 0o777) == "0o600"
    offsite.came(tmp_path, "d")
    assert offsite.failing(tmp_path, "d") is None
