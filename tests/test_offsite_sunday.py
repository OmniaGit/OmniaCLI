# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 8, «La prima domenica» (§16.7, UX-016 criterion 12): the first Sunday of the month the restore try
of the automatic backups is made from the off-site copy of that night, by a job on the instance after the copy came:
the copy brought into a folder 700 on the disk of the backups, decrypted, its SHA-256 checked against the receipt of
the file here, then the plugin's verify_backup, and the folder deleted. Not enough room: the try is on the file here
and the job ends with warnings. A copy that does not decrypt or is not the backup made here fails the run's row and
«If it fails, tell» once. The other Sundays the try is on the file here, as before. The result goes in the receipt
with where it came from, and the copy's pill says it; a workspace's people never read the machine's destination."""

import asyncio
import collections
import datetime
import json
import shutil

import pytest

from omniacli import backupcheck, destinations, i18n, notify, offsite, offsitefacts, offsitestopped, pullcrypto, schedules

from .test_app import AUTH, POST, client, wait_job  # noqa: F401 - the client fixture
from .test_destinations import rclone  # noqa: F401 - the rclone fixture
from .test_offsite_queue import NAME, SECRET, _default, _dest, _there
from .test_workspaces import basic, workspaces  # noqa: F401 - the workspaces fixture

FIRST_SUNDAY, SECOND_SUNDAY = "2026-12-06", "2026-12-13"
SCHEDULE = "/api/servers/srv/production/backup-schedule"


@pytest.fixture
def tried(env, monkeypatch):
    """verify_backup of the instance's plugin: the paths it was given."""
    plugin = type(env["settings"].servers["srv"].production.plugin)
    paths = []

    async def verify_backup(self, job, instance, path):
        paths.append(path)
        assert path.is_file()
        return {"modules": 9, "users": 1, "companies": 1, "last": "2026-12-06 02:00"}
    monkeypatch.setattr(plugin, "has_verify", property(lambda self: True))
    monkeypatch.setattr(plugin, "verify_backup", verify_backup)
    return paths


@pytest.fixture
def told(monkeypatch):
    subjects = []

    async def send(options, recipients, subject, text, **kwargs):
        subjects.append(subject)
        return []
    monkeypatch.setattr(notify, "send", send)
    return subjects


async def _schedule(client):  # noqa: F811
    body = {"enabled": True, "time": "02:30", "daily": 7, "weekly": 4, "monthly": 12, "verify": True,
            "notify": ["ops@acme.it"]}
    assert (await client.post(SCHEDULE, headers=POST, json=body)).status_code == 200


async def _night(client, day, monkeypatch):  # noqa: F811
    """The schedule run on day (the test clock), its copy and its try: (run, copy, try or None)."""
    monkeypatch.setenv(schedules.TEST_TODAY, day)
    resp = await client.post("/api/schedules/backup.srv.production/run", headers=POST)
    run = await wait_job(client, resp.json()["job"])
    copies = run["result"].get("offsite_jobs") or []
    copy = await wait_job(client, copies[0]) if copies else None
    trial = None
    if copy is not None and copy["result"].get("offsite_try"):
        trial = await wait_job(client, copy["result"]["offsite_try"])
    return run, copy, trial


def _said(job, text):
    """Whether the job's log has the line text (its time left out)."""
    return any(line.split(" ", 1)[-1] == text for line in job["lines"])


def _folder(settings):
    return settings.backup_dir / "srv" / "production"


async def _row(client, file):  # noqa: F811
    rows = (await client.get("/api/servers/srv/production/backups?offsite=1&wait=1",
                             headers={"Authorization": AUTH})).json()
    return next(r for r in rows if r["file"] == file)


def test_the_first_sunday_of_the_month():
    assert schedules.first_of_month(datetime.date(2026, 12, 6), 6)
    assert not schedules.first_of_month(datetime.date(2026, 12, 13), 6)
    assert not schedules.first_of_month(datetime.date(2026, 12, 5), 6)
    assert schedules.first_of_month(datetime.date(2027, 1, 3), 6)


def test_the_test_clock(monkeypatch):
    monkeypatch.delenv(schedules.TEST_TODAY, raising=False)
    assert schedules.today() == datetime.date.today()
    monkeypatch.setenv(schedules.TEST_TODAY, FIRST_SUNDAY)
    assert schedules.today().isoformat() == FIRST_SUNDAY
    # not a date: the real one
    monkeypatch.setenv(schedules.TEST_TODAY, "sunday")
    assert schedules.today() == datetime.date.today()


async def test_the_first_sunday_tries_from_the_copy(client, env, rclone, tried, told, monkeypatch):  # noqa: F811
    settings = env["settings"]
    await _schedule(client)
    _default(settings, _dest(rclone["root"]))
    run, copy, trial = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert run["status"] == "success", run["lines"]
    # the run does not try the file here: it says the try is from the copy, after it
    assert _said(run, f"--- Restore try from the copy in {NAME}: after its copy"), run["lines"]
    assert copy["status"] == "success", copy["lines"]
    assert trial is not None and trial["status"] == "success", trial and trial["lines"]
    assert trial["instances"] == ["srv/production"] and trial["title"].startswith("Restore try of scheduled_")
    assert _said(trial, f"--- Try from the copy in {NAME}")
    assert any("its SHA-256 is the one of the backup made here" in line for line in trial["lines"])
    # the try makes no backup: the backup of its run, made the same second, is not its own (no copy named, lab4)
    assert not [line for line in trial["lines"] if "Off-site copy:" in line], trial["lines"]
    assert not trial["result"].get("offsite_jobs")
    [made] = [p for p in _folder(settings).iterdir() if p.suffix == ".zip"]
    # verify_backup got the copy brought here, not the file here; its folder is gone
    assert len(tried) == 1 and tried[0] != made and tried[0].name == made.name
    assert tried[0].parent.parent == settings.backup_dir and tried[0].parent.name.startswith(offsite.TRY_PREFIX)
    assert not [p for p in settings.backup_dir.iterdir() if p.name.startswith(offsite.TRY_PREFIX)]
    # the receipt says where it came from; the listing says it is from a copy without naming it
    verified = backupcheck.load(made.parent)[made.name]["verified"]
    assert verified["ok"] and verified["from"] == NAME and verified["modules"] == 9
    row = await _row(client, made.name)
    assert row["verified"]["ok"] and row["verified"]["from_copy"] and "from" not in row["verified"]
    [pill] = row["places"]["offsite"]
    assert pill["destination"] == NAME and pill["tried"] == verified["time"]
    # the run's row: success, with its copy and its try
    entry = (await client.get(SCHEDULE, headers={"Authorization": AUTH})).json()["last"]
    assert entry["status"] == "success" and entry["trial"] == trial["id"], entry
    assert told == []
    # the schedule's last try says it is from a copy, without naming it
    last = (await client.get(SCHEDULE, headers={"Authorization": AUTH})).json()["verified"]
    assert last["from_copy"] and "from" not in last


async def test_the_other_sundays_try_the_file_here(client, env, rclone, tried, monkeypatch):  # noqa: F811
    settings = env["settings"]
    await _schedule(client)
    _default(settings, _dest(rclone["root"]))
    run, copy, trial = await _night(client, SECOND_SUNDAY, monkeypatch)
    assert run["status"] == "success" and copy["status"] == "success", run["lines"]
    assert trial is None and not [line for line in run["lines"] if "Restore try from the copy" in line]
    [made] = [p for p in _folder(settings).iterdir() if p.suffix == ".zip"]
    assert tried == [made]
    assert "from" not in backupcheck.load(made.parent)[made.name]["verified"]
    # a day that is not its day: no try at all
    tried.clear()
    await asyncio.sleep(1.05)
    await _night(client, "2026-12-07", monkeypatch)
    assert tried == []


async def test_a_first_sunday_without_a_destination_tries_the_file_here(client, env, tried, monkeypatch):  # noqa: F811
    await _schedule(client)
    run, copy, trial = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert run["status"] == "success" and copy is None and trial is None, run["lines"]
    [made] = [p for p in _folder(env["settings"]).iterdir() if p.suffix == ".zip"]
    assert tried == [made]


def _changed_after_copy(monkeypatch, rclone, how):  # noqa: F811
    """The copy changed there once it is whole (its facts written): how(copy path, receipts folder, name)."""
    real = offsitefacts.put

    async def put(job, dest, folder, copy, facts, said=""):
        await real(job, dest, folder, copy, facts, said)
        how(_there(rclone) / copy, facts)
    monkeypatch.setattr(offsitefacts, "put", put)


async def test_a_copy_with_a_byte_changed_fails_the_run_and_tells_once(client, env, rclone, tried, told,  # noqa: F811
                                                                     monkeypatch):
    settings = env["settings"]
    await _schedule(client)
    _default(settings, _dest(rclone["root"]))

    def flip(path, facts):
        data = bytearray(path.read_bytes())
        data[len(data) // 2] ^= 0x01
        path.write_bytes(bytes(data))
    _changed_after_copy(monkeypatch, rclone, flip)
    run, copy, trial = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert run["status"] == "success" and copy["status"] == "success", copy["lines"]
    assert trial["status"] == "failed" and "does not decrypt" in trial["error"], trial["lines"]
    assert tried == []
    # «If it fails, tell» once, the job says it; the run's row fails for its try
    assert len(told) == 1 and "restore try from the off-site copy failed" in told[0]
    assert _said(trial, "--- notified: ops@acme.it"), trial["lines"]
    entry = (await client.get(SCHEDULE, headers={"Authorization": AUTH})).json()["last"]
    assert entry["status"] == "failed" and entry["message"].startswith("Restore try from the off-site copy failed"), entry
    [made] = [p for p in _folder(settings).iterdir() if p.suffix == ".zip"]
    verified = backupcheck.load(made.parent)[made.name]["verified"]
    assert not verified["ok"] and verified["from"] == NAME and "does not decrypt" in verified["detail"]
    # the pill says no try from it; the folder of the try is gone; one thing to look at
    row = await _row(client, made.name)
    assert not row["places"]["offsite"][0].get("tried") and not row["verified"]["ok"]
    assert not [p for p in settings.backup_dir.iterdir() if p.name.startswith(offsite.TRY_PREFIX)]
    watch = (await client.get("/api/map?part=all", headers={"Authorization": AUTH})).json()["verdict"]["watch"]
    assert [w["job"] for w in watch if w["kind"] == "job_failed"] == [trial["id"]], watch


async def test_a_copy_that_is_not_the_backup_made_here_fails(client, env, rclone, tried, told,  # noqa: F811
                                                              monkeypatch):
    """Whole, it decrypts, and it is another file: its SHA-256 against the receipt of the file here."""
    settings = env["settings"]
    await _schedule(client)
    dest = _dest(rclone["root"])
    _default(settings, dest)

    def other(path, facts):
        plain = path.with_name("other.zip")
        plain.write_bytes(b"PK another backup")
        pullcrypto.encrypt_file(pullcrypto.parse_key(dest.key), destinations.CONTEXT, plain, path)
        plain.unlink()
    _changed_after_copy(monkeypatch, rclone, other)
    run, copy, trial = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert trial["status"] == "failed" and "is not the backup made here" in trial["error"], trial["lines"]
    assert tried == [] and len(told) == 1


async def test_not_enough_room_tries_the_file_here(client, env, rclone, tried, told, monkeypatch):  # noqa: F811
    """Room for the copy (the file and a margin) but not for the try (the copy and the file decrypted, or the file and
    what it unpacks into): the try on the file here, the job with warnings, one thing to look at."""
    settings = env["settings"]
    await _schedule(client)
    _default(settings, _dest(rclone["root"]))
    real = shutil.disk_usage
    usage = collections.namedtuple("usage", "total used free")

    def disk_usage(path):
        found = real(path)
        if str(path).startswith(str(settings.backup_dir)):
            # the backup and the margin: room for its copy, not for the try (twice the backup and the margin)
            size = max([p.stat().st_size for p in _folder(settings).glob("*.zip")] or [0])
            return usage(found.total, found.used, offsite.SPACE_MARGIN + size + 1)
        return found
    monkeypatch.setattr(offsite.shutil, "disk_usage", disk_usage)
    run, copy, trial = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert copy["status"] == "success", copy["lines"]
    assert trial["status"] == "success" and trial["outcome"] == "warned", trial["lines"]
    assert any("Not enough space on the disk of the backups to try the copy" in w for w in trial["result"]["warnings"])
    [made] = [p for p in _folder(settings).iterdir() if p.suffix == ".zip"]
    assert tried == [made] and told == []
    assert "from" not in backupcheck.load(made.parent)[made.name]["verified"]
    watch = (await client.get("/api/map?part=all", headers={"Authorization": AUTH})).json()["verdict"]["watch"]
    assert [w["job"] for w in watch if w["kind"] == "job_warned"] == [trial["id"]], watch


async def test_a_copy_that_fails_tries_the_file_here(client, env, rclone, tried, monkeypatch):  # noqa: F811
    await _schedule(client)
    _default(env["settings"], _dest(rclone["root"] / "stopped"))
    run, copy, trial = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert copy["status"] == "failed" and trial is not None, copy["lines"]
    assert trial["outcome"] == "warned" and any("did not come" in w for w in trial["result"]["warnings"])
    [made] = [p for p in _folder(env["settings"]).iterdir() if p.suffix == ".zip"]
    assert tried == [made]


async def test_a_try_interrupted_is_taken_again_and_its_folder_swept(client, env, rclone, tried,  # noqa: F811
                                                                     monkeypatch):
    settings = env["settings"]
    await _schedule(client)
    _default(settings, _dest(rclone["root"]))
    run, copy, trial = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert trial["status"] == "success"
    [made] = [p for p in _folder(settings).iterdir() if p.suffix == ".zip"]
    # as if OmniaCLI stopped in the middle: the try asked and not ended, its folder left
    data = backupcheck.load(made.parent)
    data[made.name]["try_from"] = {"destination": NAME, "run": run["id"], "job": "gone"}
    backupcheck.save(made.parent, data)
    left = settings.backup_dir / f"{offsite.TRY_PREFIX}gone"
    left.mkdir(mode=0o700)
    (left / made.name).write_bytes(b"half")
    queue = client.app.state.offsite_queue
    queue.sweep()
    assert not left.exists()
    tried.clear()
    [again] = queue.scan()
    assert (await wait_job(client, again.id))["status"] == "success" and len(tried) == 1
    assert "try_from" not in backupcheck.load(made.parent)[made.name]
    assert queue.scan() == []


async def test_a_workspace_never_reads_the_machines_destination(workspaces, client, env, rclone, tried,  # noqa: F811
                                                                 monkeypatch):
    settings = env["settings"]
    await _schedule(client)
    _default(settings, _dest(rclone["root"]))
    run, copy, trial = await _night(client, FIRST_SUNDAY, monkeypatch)
    assert trial["status"] == "success", trial["lines"]
    assert _said(trial, f"--- Try from the copy in {destinations.OF_THE_SERVER}")
    # the run, its copy (the review of 06f5dc1: rclone's command line named the folder) and the try
    raws = [(await client.get(f"/api/jobs/{j}", headers=basic("mario"))).text
            for j in (run["id"], copy["id"], trial["id"])]
    raws.append((await client.get("/api/servers/srv/production/backups?offsite=1&wait=1", headers=basic("mario"))).text)
    raws.append((await client.get("/api/backups?wait=1", headers=basic("mario"))).text)
    for raw in raws:
        assert NAME not in raw and "copies/odoo" not in raw and SECRET not in raw, raw[:300]
    rows = json.loads(raws[3])
    assert any(p.get("tried") for r in rows for p in r["places"]["offsite"])


def test_a_setting_inside_the_name_of_the_destination_keeps_its_name():
    """lab4: the SFTP user «vault» of the destination «s8-vault» made an error say «s8-s8-vault», then «s8-a destination
    of the server» to a workspace: the name of the destination stays whole, every place and setting becomes it."""
    dest = destinations.parse_destination("s8-vault", {
        "kind": "sftp", "path": "copies", "settings": {"host": "172.30.0.38", "user": "vault", "pass": SECRET},
        "key": pullcrypto.new_key()})
    text = "x.ocpf does not decrypt with the key of s8-vault; sftp://vault@172.30.0.38/copies/x"
    said = offsitestopped.hidden(text, dest)
    assert said == "x.ocpf does not decrypt with the key of s8-vault; sftp://s8-vault@s8-vault/s8-vault/x", said


def test_the_words_of_the_try_in_italian():
    """The step of UX-016 criterion 12 and what the try's job, its row and its mail say (lab4: the error and «not
    notified» stayed in English)."""
    lines = {"00:13:47 --- Try from the copy in sftp-a": "00:13:47 --- Prova dalla copia in sftp-a",
             "--- Restore try from the copy in sftp-a: after its copy":
                 "--- Prova di ripristino dalla copia in sftp-a: dopo la sua copia",
             "FAILED: x.zip.ocpf does not decrypt with the key of sftp-a: another key, or the copy is damaged":
                 "FALLITO: x.zip.ocpf non si decifra con la chiave di sftp-a: un'altra chiave, o la copia è danneggiata",
             "--- not notified: no SMTP server on the Options page: the emails are not sent":
                 "--- non avvisati: nessun server SMTP nella pagina Impostazioni: le email non partono"}
    for english, italian in lines.items():
        assert i18n.tr("it", english) == italian
    for english in ("Restore try of x.zip from its copy in sftp-a", "its SHA-256 is the one of the backup made here",
                    "Restore try from the off-site copy failed: x", "restore tried from this copy on {date}",
                    "OmniaCLI lab: schedule backup.srv.production restore try from the off-site copy failed on srv/production",
                    "Not enough space on the disk of the backups to try the copy: 2.0 GB needed, 1.0 GB free: the try is "
                    "on the file here"):
        assert i18n.tr("it", english) != english, english


def _chatty(rclone, fail=False):  # noqa: F811
    """The fake rclone says, as a real one does, the host, the user and the folder of the destination on a copy
    (and fails it when fail)."""
    script = rclone["root"].parent / "bin" / "rclone"
    script.write_text(script.read_text().replace(
        'if args[0] == "obscure":',
        'if args[0] == "copyto" and any(a.startswith("omniacli:") for a in args[1:]):\n'
        '    there = [a for a in args[1:] if a.startswith("omniacli:")][0]\n'
        '    print("INFO  : sftp://" + env.get("RCLONE_CONFIG_OMNIACLI_USER", "") + "@"\n'
        '          + env.get("RCLONE_CONFIG_OMNIACLI_HOST", "") + " " + there)\n'
        + ('    print("ERROR : " + env.get("RCLONE_CONFIG_OMNIACLI_HOST", "") + ": connection refused"); sys.exit(1)\n'
           if fail else '')
        + 'if args[0] == "obscure":', 1))


@pytest.mark.parametrize("fail", [False, True])
async def test_the_copy_job_never_names_where_the_machines_destination_is(workspaces, client, env, rclone,  # noqa: F811
                                                                          fail):
    """The review of 06f5dc1 (slice 2): the job of the copy of a workspace's backup to the machine's destination
    logged rclone's command line (the folder) and its output (the host, the user); every line said as «a destination
    of the server», failed or not."""
    settings = env["settings"]
    user = "vaultkeeper"
    dest = destinations.parse_destination(NAME, {
        "kind": "sftp", "path": "copies/odoo", "settings": {"host": str(rclone["root"]), "user": user, "pass": SECRET},
        "key": pullcrypto.new_key()})
    _default(settings, dest)
    _chatty(rclone, fail)
    resp = await client.post("/servers/srv/production/backup", headers=POST, data={})
    assert resp.status_code in (200, 303), resp.text
    made = next(j for j in client.app.state.jobs.recent(20) if j.title.startswith("Backup") and "srv/production" in j.instances)
    done = await wait_job(client, made.id)
    copy = await wait_job(client, done["result"]["offsite_jobs"][0])
    assert copy["status"] == ("failed" if fail else "success"), copy["lines"]
    assert any(destinations.OF_THE_SERVER in line for line in copy["lines"] if "sftp://" in line), copy["lines"]
    raw = (await client.get(f"/api/jobs/{copy['id']}", headers=basic("mario"))).text
    for word in (NAME, "copies/odoo", user, str(rclone["root"]), SECRET):
        assert word not in raw, (word, raw[:600])


def test_a_setting_inside_a_host_leaves_no_part_of_it():
    """The review of 06f5dc1: one regex alternation matched the user «abc» at the start of «abcd.example.com» and left
    «d.example.com»; every word becomes a sentinel the longest first, then the sentinel the name."""
    dest = destinations.parse_destination("vault", {
        "kind": "sftp", "path": "copies", "settings": {"host": "bcd.example.com", "user": "abc", "pass": SECRET},
        "key": pullcrypto.new_key()})
    said = destinations.hidden("sftp://abc@abcd.example.com/copies", dest, destinations.OF_THE_SERVER)
    for word in ("abc", "bcd", "example", "copies", "vault"):
        assert word not in said, said
    assert destinations.hidden("on vault", dest) == "on vault"
