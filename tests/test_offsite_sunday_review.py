# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 8, the review of 06f5dc1: the try holds the instance only for the restore, never for the download; an
ask whose copy never comes or whose destination changed is tried on the file here; a try stopped or failed before it
starts leaves nothing behind (and a failure is written and told); any error of the download is a failure written and
told; the test clock says itself; one try from the copy a day."""

import asyncio
import datetime
import logging

from omniacli import backupcheck, destinations, offsite, offsiterestore, schedules
from omniacli.jobs import STOPPED

from .test_app import POST, client, wait_job  # noqa: F401 - the client fixture
from .test_destinations import rclone  # noqa: F401 - the rclone fixture
from .test_offsite_queue import NAME, _default, _dest
from .test_offsite_sunday import FIRST_SUNDAY, _folder, _night, _said, _schedule, told, tried  # noqa: F401


async def test_the_try_holds_the_instance_only_for_the_restore(client, env, rclone, tried, monkeypatch):  # noqa: F811
    settings = env["settings"]
    await _schedule(client)
    _default(settings, _dest(rclone["root"]))
    jobs = client.app.state.jobs
    real, arrived, go = offsiterestore.bring, asyncio.Event(), asyncio.Event()

    async def slow(dest, folder, copy, here):
        arrived.set()
        await go.wait()
        return await real(dest, folder, copy, here)
    monkeypatch.setattr(offsiterestore, "bring", slow)
    monkeypatch.setenv(schedules.TEST_TODAY, FIRST_SUNDAY)
    resp = await client.post("/api/schedules/backup.srv.production/run", headers=POST)
    run = await wait_job(client, resp.json()["job"])
    copy = await wait_job(client, run["result"]["offsite_jobs"][0])
    await asyncio.wait_for(arrived.wait(), 10)
    # downloading: the instance is free, another job on it runs and ends
    assert not jobs.is_busy("srv/production") and jobs.running_on("srv/production") is None

    async def other(job):
        job.log("an update")
    done = await wait_job(client, jobs.submit("Update srv/production", ["srv/production"], "test", other).id)
    assert done["status"] == "success"
    go.set()
    trial = await wait_job(client, copy["result"]["offsite_try"])
    assert trial["status"] == "success" and len(tried) == 1, trial["lines"]


def _ask(settings, name, destination, hours_ago):
    folder = _folder(settings)
    data = backupcheck.load(folder)
    at = (datetime.datetime.now() - datetime.timedelta(hours=hours_ago)).isoformat(timespec="seconds")
    data[name][offsite.TRY_KEY] = {"destination": destination, "run": "r1", "job": "", "at": at}
    backupcheck.save(folder, data)


async def _made_without_copy(client, settings):  # noqa: F811
    """A backup made here whose copy never started (its destination's since after it)."""
    resp = await client.post("/servers/srv/production/backup", headers=POST, data={})
    assert resp.status_code in (200, 303)
    job = next(j for j in client.app.state.jobs.recent(20) if j.title.startswith("Backup") and "srv/production" in j.instances)
    await wait_job(client, job.id)
    [made] = [p for p in _folder(settings).iterdir() if p.suffix == ".zip"]
    return made


async def test_an_ask_whose_copy_never_comes_is_tried_here(client, env, rclone, tried):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]), since="2999-01-01T00:00:00")
    made = await _made_without_copy(client, settings)
    queue = client.app.state.offsite_queue
    # asked an hour ago: it waits
    _ask(settings, made.name, NAME, 1)
    assert queue.scan() == []
    # asked longer than TRY_WAIT ago: on the file here, with a warning
    _ask(settings, made.name, NAME, offsite.TRY_WAIT / 3600 + 1)
    [trial] = queue.scan()
    done = await wait_job(client, trial.id)
    assert done["outcome"] == "warned" and tried == [made], done["lines"]
    assert any("did not come within" in w for w in done["result"]["warnings"])
    assert offsite.TRY_KEY not in backupcheck.load(made.parent)[made.name]


async def test_an_ask_whose_destination_changed_is_tried_here(client, env, rclone, tried):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]), since="2999-01-01T00:00:00")
    made = await _made_without_copy(client, settings)
    _ask(settings, made.name, "gone-away", 1)
    [trial] = client.app.state.offsite_queue.scan()
    done = await wait_job(client, trial.id)
    assert done["outcome"] == "warned" and tried == [made], done["lines"]
    assert any("is no longer the destination of srv/production" in w for w in done["result"]["warnings"])


async def test_a_try_stopped_before_it_starts_leaves_nothing(client, env, rclone, tried):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]), since="2999-01-01T00:00:00")
    made = await _made_without_copy(client, settings)
    queue, jobs = client.app.state.offsite_queue, client.app.state.jobs
    offsite.write_receipt(made.parent, made.name, NAME, copied=destinations.now(), error="")
    _ask(settings, made.name, NAME, 1)
    lock = jobs.lock(offsite.TRY_LOCK)
    await lock.acquire()
    try:
        [trial] = queue.scan()
        await asyncio.sleep(0.05)
        assert jobs.stop(trial.id, "admin")
        done = await wait_job(client, trial.id)
    finally:
        lock.release()
    assert done["status"] == STOPPED and tried == []
    assert not queue._trying and offsite.TRY_KEY not in backupcheck.load(made.parent)[made.name]
    assert queue.scan() == []


async def test_a_try_refused_before_it_starts_is_written_and_told(client, env, rclone, tried, told):  # noqa: F811
    settings = env["settings"]
    await _schedule(client)
    _default(settings, _dest(rclone["root"]), since="2999-01-01T00:00:00")
    made = await _made_without_copy(client, settings)
    queue, jobs = client.app.state.offsite_queue, client.app.state.jobs
    offsite.write_receipt(made.parent, made.name, NAME, copied=destinations.now(), error="")
    _ask(settings, made.name, NAME, 1)
    jobs.frozen = lambda key: "moved to another machine" if key == "srv/production" else ""
    [trial] = queue.scan()
    done = await wait_job(client, trial.id)
    await asyncio.sleep(0.2)
    assert done["status"] == "failed" and tried == []
    verified = backupcheck.load(made.parent)[made.name]["verified"]
    assert not verified["ok"] and "moved to another machine" in verified["detail"] and verified["from"] == NAME
    assert len(told) == 1 and "restore try from the off-site copy failed" in told[0]
    assert not queue._trying and offsite.TRY_KEY not in backupcheck.load(made.parent)[made.name]


async def test_any_error_of_the_download_is_written_and_told(client, env, rclone, tried, told,  # noqa: F811
                                                            monkeypatch):
    settings = env["settings"]
    await _schedule(client)
    _default(settings, _dest(rclone["root"]))

    async def broken(dest, folder, copy, here):
        raise OSError(f"No space left on device: {rclone['root']}/copies/odoo")
    monkeypatch.setattr(offsiterestore, "bring", broken)
    run, copy, trial = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert trial["status"] == "failed" and "No space left on device" in trial["error"], trial["lines"]
    assert str(rclone["root"]) not in trial["error"] and "copies/odoo" not in trial["error"]
    [made] = [p for p in _folder(settings).iterdir() if p.suffix == ".zip"]
    verified = backupcheck.load(made.parent)[made.name]["verified"]
    assert not verified["ok"] and "No space left" in verified["detail"] and len(told) == 1


async def test_the_test_clock_says_itself(client, env, rclone, tried, monkeypatch, caplog):  # noqa: F811
    await _schedule(client)
    run, _, _ = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert _said(run, f"--- test clock: {FIRST_SUNDAY}"), run["lines"]
    monkeypatch.delenv(schedules.TEST_TODAY)
    await asyncio.sleep(1.05)
    resp = await client.post("/api/schedules/backup.srv.production/run", headers=POST)
    again = await wait_job(client, resp.json()["job"])
    assert not [line for line in again["lines"] if "test clock" in line]
    # at the start, a warning while it is set
    monkeypatch.setenv(schedules.TEST_TODAY, FIRST_SUNDAY)
    with caplog.at_level(logging.WARNING, logger="omniacli.schedules"):
        assert schedules.test_clock_warning()
    assert any(schedules.TEST_TODAY in r.getMessage() for r in caplog.records)
    monkeypatch.delenv(schedules.TEST_TODAY)
    assert not schedules.test_clock_warning()


async def test_one_try_from_the_copy_a_day(client, env, rclone, tried, monkeypatch):  # noqa: F811
    """A crontab that fires several times on the first Sunday: its first run tries from the copy, the others the file
    here."""
    settings = env["settings"]
    await _schedule(client)
    _default(settings, _dest(rclone["root"]))
    run, copy, trial = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert trial is not None and trial["status"] == "success"
    tried.clear()
    await asyncio.sleep(1.05)
    again, copy2, trial2 = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert trial2 is None and not [line for line in again["lines"] if "Restore try from the copy" in line]
    assert len(tried) == 1 and tried[0].parent == _folder(settings), tried
