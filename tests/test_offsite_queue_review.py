# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 2 after its review: «If it fails, tell» kept in the streak (an automatic copy failing after a streak
opened by a backup by hand still tells, once); a copy stopped by hand is not taken again by the round; the job that
made a backup names its copy even when the round started it, or it already ended; the row of the schedule follows
the copy named in the receipt (a copy interrupted by a restart and made again); a backup gone before its copy is no
failure; the rotation off site is the one of before this slice (scheduled_ in the destination of now, nothing else:
facts come with slice 3); the name of the machine's destination never in the error a workspace reads; the strings
said in Italian; a backup given up after its tries is said; the copy runs at the lowest CPU and disk priority."""

import asyncio
import datetime
import json
import os
import threading

from omniacli import backupcheck, destinations, i18n, offsite, ops, pullcrypto, schedules
from omniacli.config import Workspace
from omniacli.jobs import INTERRUPTED, SUCCESS, Job, JobFailed, JobManager

from .test_app import AUTH, client, wait_job  # noqa: F401 - the client fixture
from .test_destinations import rclone  # noqa: F401 - the rclone fixture
from .test_offsite_queue import NAME, _default, _dest, _there

FOLDER = ("srv", "production")


def _made(settings, name, content=b"zip"):
    folder = settings.backup_dir.joinpath(*FOLDER)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(content)
    data = backupcheck.load(folder)
    data[name] = {"sha256": "x", "here": True}
    backupcheck.save(folder, data)
    return path


def _job(job_id="c1"):
    return Job(id=job_id, title="Off-site copy", instances=["srv/production"], source=offsite.SOURCE)


async def test_an_automatic_copy_tells_after_a_streak_opened_by_hand(env, monkeypatch):
    settings = env["settings"]
    told = []

    async def tell(instance, what, detail):
        told.append(what)
        return "--- notified: ops@acme.it"

    async def down(*args, **kwargs):
        raise JobFailed("destination down")
    monkeypatch.setattr(destinations, "upload", down)
    destinations.save_destinations(settings.destinations_file, {NAME: _dest(settings.backup_dir)})
    queue = offsite.OffsiteQueue(settings, JobManager(env["tmp"] / "jobs2"), lambda key: None, tell=tell)
    instance = settings.instance(*FOLDER)
    hand = _made(settings, "DB_production_20261130_100000.zip")
    auto = _made(settings, "scheduled_DB_production_20261130_023000.zip")
    for path in (hand, auto, auto):
        try:
            await queue.copy(_job(), instance, path, NAME)
        except JobFailed:
            pass
    # the streak was opened by the backup by hand: the first automatic copy that fails tells, the next one no more
    assert told == ["off-site copy failed on srv/production"]
    assert offsite.failing(hand.parent, NAME)["told"] is True


async def test_a_copy_stopped_by_hand_is_not_taken_again(client, env, rclone, monkeypatch):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]))
    path = _made(settings, "DB_production_20261130_100000.zip")
    queue, jobs = client.app.state.offsite_queue, client.app.state.jobs

    async def slow(*args, **kwargs):
        await asyncio.sleep(30)
    monkeypatch.setattr(destinations, "upload", slow)
    [copy] = queue.scan()
    for _ in range(100):
        if copy.status == "running":
            break
        await asyncio.sleep(0.02)
    assert jobs.stop(copy.id, "admin")
    assert (await wait_job(client, copy.id))["status"] == "stopped"
    mark = offsite.receipt(path.parent, path.name, NAME)
    assert mark["error"].startswith("stopped by admin") and mark["tries"] == 1 and mark["stopped"]
    later = datetime.datetime.now() + datetime.timedelta(seconds=offsite.RETRY_AFTER + 1)
    assert queue.pending(settings.instance(*FOLDER), now=later)[1] == []
    # a stop is not a failure of the destination: no streak, nothing told
    assert offsite.failing(path.parent, NAME) is None


async def test_the_job_names_its_copy_when_the_round_started_it(client, env, rclone):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]), since="2000-01-01T00:00:00")
    queue, jobs = client.app.state.offsite_queue, client.app.state.jobs
    linked = []
    queue.copied = lambda job_id, copy_id: linked.append((job_id, copy_id))
    instance = settings.instance(*FOLDER)
    folder = settings.backup_dir.joinpath(*FOLDER)
    started = {}

    async def backup_then_more(job):
        made = await ops.backup_into(job, instance, folder)
        # the round, while this job still runs (its verify, Git pull or script steps)
        [copy] = queue.scan()
        started[made.name] = copy.id
        if job.title.endswith("waits"):
            await wait_job(client, copy.id)
        await asyncio.sleep(0.1)

    for title in ("Backup and a pull", "Backup and a pull, the copy ended first: waits"):
        made = jobs.submit(title, ["srv/production"], "test", backup_then_more)
        done = await wait_job(client, made.id)
        [copy_id] = done["result"]["offsite_jobs"]
        assert copy_id in started.values() and f"Off-site copy: job {copy_id}" in "\n".join(done["lines"])
        assert (made.id, copy_id) in linked
        await wait_job(client, copy_id)
        await asyncio.sleep(1.05)


def test_the_row_follows_the_copy_named_in_the_receipt(env, tmp_path):
    jobs = JobManager(tmp_path / "jobs")
    history = schedules.ScheduleHistory(tmp_path / "history.json")
    sch = schedules.parse_schedule("backup.srv.production", {"instance": "srv/production", "cron": "0 2 * * *",
                                                              "backup": {"daily": 7}})
    for job_id, status in (("b1", SUCCESS), ("c1", INTERRUPTED), ("c2", SUCCESS)):
        jobs.jobs[job_id] = Job(id=job_id, title=job_id, instances=["srv/production"], source="s", status=status)
    history.add(sch, {"time": "2026-11-30T02:00:00", "trigger": "cron", "job": "b1", "status": "running"})
    history.copied("b1", "c1")
    # interrupted by a restart: not a failure of the row, the round copies again
    [row] = history.runs(sch.name, jobs)
    assert row["status"] == SUCCESS and not row.get("offsite")
    # the copy made again in a new job: the row follows it
    history.recopied("c1", "c2")
    [row] = history.runs(sch.name, jobs)
    assert row["copy"] == "c2" and row["status"] == SUCCESS


async def test_the_queue_relinks_a_copy_made_again(client, env, rclone):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]), since="2000-01-01T00:00:00")
    queue = client.app.state.offsite_queue
    again = []
    queue.recopied = lambda old, new: again.append((old, new))
    path = _made(settings, "scheduled_DB_production_20261130_020000.zip")
    offsite.write_receipt(path.parent, path.name, NAME, tried=destinations.now(), job="interrupted-one")
    [copy] = queue.scan()
    assert again == [("interrupted-one", copy.id)]
    await wait_job(client, copy.id)


async def test_a_backup_gone_before_its_copy_is_no_failure(env):
    settings = env["settings"]
    destinations.save_destinations(settings.destinations_file, {NAME: _dest(settings.backup_dir)})
    queue = offsite.OffsiteQueue(settings, JobManager(env["tmp"] / "jobs2"), lambda key: None)
    path = _made(settings, "pre-update_DB_production_20261130_100000.zip")
    path.unlink()
    job = _job()
    await queue.copy(job, settings.instance(*FOLDER), path, NAME)
    assert offsite.failing(path.parent, NAME) is None and not job.result.get("warnings")
    assert any("no longer in the backups" in line for line in job.lines)


async def test_the_rotation_off_site_in_the_destinations_of_before(client, env, rclone):  # noqa: F811
    """(Slice 3: the facts tell this machine's copies) the rotation by kind in the destination of now and in the one of
    before the receipts name: the copies of before the facts are this machine's."""
    settings = env["settings"]
    old = _dest(rclone["root"] / "old", name="old-one")
    (rclone["root"] / "old").mkdir()
    now = _dest(rclone["root"])
    destinations.save_destinations(settings.destinations_file, {NAME: now, "old-one": old})
    choices = destinations.load_choices(settings.destinations_file)
    choices.default, choices.default_since = NAME, "2000-01-01T00:00:00"
    destinations.save_choices(settings.destinations_file, choices)
    there, before = _there(rclone), rclone["root"] / "old" / "copies" / "odoo" / "srv" / "production"
    for folder in (there, before):
        folder.mkdir(parents=True)
        for day in range(1, 9):
            for prefix in ("pre-update_", "scheduled_"):
                (folder / f"{prefix}DB_production_202611{day:02d}_020000.zip.ocpf").write_bytes(b"x")
    made = _made(settings, "scheduled_DB_production_20261130_020000.zip")
    offsite.write_receipt(made.parent, made.name, "old-one", copied="2026-11-01T00:00:00")
    [copy] = client.app.state.offsite_queue.scan()
    assert (await wait_job(client, copy.id))["status"] == "success"
    assert len(list(there.glob("pre-update_*.ocpf"))) == 3 and len(list(before.glob("pre-update_*.ocpf"))) == 3
    assert len(list(there.glob("scheduled_*.ocpf"))) < 9 and len(list(before.glob("scheduled_*.ocpf"))) <= 8


async def test_a_workspace_never_reads_the_name_of_a_destination_gone(env):
    settings = env["settings"]
    settings.workspaces["acme"] = Workspace("acme", servers=["srv"])
    queue = offsite.OffsiteQueue(settings, JobManager(env["tmp"] / "jobs2"), lambda key: None)
    path = _made(settings, "DB_production_20261130_100000.zip")
    try:
        await queue.copy(_job(), settings.instance(*FOLDER), path, "vault-of-the-provider")
    except JobFailed as exc:
        assert "vault-of-the-provider" not in str(exc), exc
    else:
        raise AssertionError("no failure")
    assert "vault-of-the-provider" not in json.dumps(offsite.failing(path.parent, "vault-of-the-provider"))


def test_the_words_said_in_italian(tmp_path):
    jobs = JobManager(tmp_path / "jobs")
    history = schedules.ScheduleHistory(tmp_path / "history.json")
    sch = schedules.parse_schedule("backup.srv.production", {"instance": "srv/production", "cron": "0 2 * * *",
                                                              "backup": {"daily": 7}})
    jobs.jobs["b1"] = Job(id="b1", title="b1", instances=["srv/production"], source="s", status=SUCCESS)
    jobs.jobs["c1"] = Job(id="c1", title="c1", instances=["srv/production"], source="s", status="failed")
    history.add(sch, {"time": "2026-11-30T02:00:00", "trigger": "cron", "job": "b1", "status": "running"})
    history.copied("b1", "c1")
    [row] = history.runs(sch.name, jobs)
    assert row["status"] == "failed" and i18n.tr("it", row["message"]) != row["message"], row["message"]
    subject = "OmniaCLI lab: schedule backup.srv.production off-site copy failed on srv/production"
    assert "copia fuori sede" in i18n.tr("it", subject)


async def test_a_backup_given_up_after_its_tries_is_said(client, env, rclone):  # noqa: F811
    settings = env["settings"]
    _default(settings, _dest(rclone["root"]), since="2000-01-01T00:00:00")
    hand = _made(settings, "DB_production_20261130_100000.zip")
    offsite.write_receipt(hand.parent, hand.name, NAME, tried="2026-11-30T10:00:00", error="down",
                          tries=offsite.TRIES)
    auto = _made(settings, "scheduled_DB_production_20261130_120000.zip")
    offsite.write_receipt(auto.parent, auto.name, NAME, copied="2026-11-30T12:05:00")
    data = (await client.get("/api/map?part=all", headers={"Authorization": AUTH})).json()
    kinds = [w["kind"] for w in data["verdict"]["watch"]]
    assert kinds == ["offsite_given_up"], data["verdict"]["watch"]
    assert "1 " in data["verdict"]["watch"][0]["text"]


async def test_the_copy_runs_at_the_lowest_priority(env, monkeypatch, tmp_path):
    settings = env["settings"]
    seen = {}

    def encrypt(key, context, source, target):
        seen["nice"] = os.getpriority(os.PRIO_PROCESS, threading.get_native_id())
        target.write_bytes(b"sealed")
    monkeypatch.setattr(pullcrypto, "encrypt_file", encrypt)

    async def run(job, cmd, **kwargs):
        seen["cmd"] = cmd
        return 0
    monkeypatch.setattr(ops, "run", run)
    monkeypatch.setattr(destinations, "rclone_path", lambda: "/usr/bin/rclone")

    async def obscured(text):  # no rclone on the CI's runner
        return "obscured"
    monkeypatch.setattr(destinations, "_obscured", obscured)
    path = _made(settings, "DB_production_20261130_100000.zip")
    dest = _dest(tmp_path)
    job = _job()
    await destinations.upload(job, dest, path, "srv/production")
    assert seen["nice"] == 19
    assert seen["cmd"][:2] == ["nice", "-n"] and "ionice" in seen["cmd"] and seen["cmd"][seen["cmd"].index("ionice") + 1] == "-c3"
    # the threads of the pool are not left at the lowest priority
    assert await asyncio.to_thread(lambda: os.getpriority(os.PRIO_PROCESS, threading.get_native_id())) == \
        os.getpriority(os.PRIO_PROCESS, 0)
