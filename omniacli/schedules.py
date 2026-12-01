# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Scheduled actions: at the times of a crontab expression, on one instance,
a backup kept by a rotation (so many days, weeks, months), a git pull of its repositories, a copy of a linked instance's database (as
Copy from link does) and a Python script of the scripts folder, each step
optional. Saved in their own file (schedules.yaml, next to the servers); the
last runs of each in a history file next to the jobs."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import json
import logging
import os
import re
import shlex
import shutil
import socket
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from croniter import croniter

from . import backupcheck, deploys, destinations, instancearchive, linkcopy, notify, ops
from .config import ROLES, SERVER_NAME, ConfigError, LinkSource, parse_link_source, parse_notify
from .jobs import FAILED, FINISHED, INTERRUPTED, SUCCESS, Job, JobFailed, JobManager
from .plugin_api import restore_fetched
from .links import link_headers

_logger = logging.getLogger(__name__)

SCHEDULE_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
SCRIPT_NAME = re.compile(r"[A-Za-z0-9._-]+\.py")
# who acts toward the link when a schedule names nobody
DEFAULT_USER = "omniacli"
_USER = re.compile(r"[A-Za-z0-9._@-]{1,64}")
DEFAULT_HISTORY = 30
DEFAULT_KEEP_BACKUPS = 3
# the routes a copy calls there need the developer role, no more
LINK_ROLE = "developer"
# the backups a schedule makes: their names start so, and only they rotate
SCHEDULED_PREFIX = "scheduled_"
# the name of a destination (destinations.NAME), whom a run tells
DESTINATION_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
# the rotation of a backup step: the newest backup of each of the last
# so many days, weeks and months
DEFAULT_ROTATION = {"daily": 7, "weekly": 4, "monthly": 12}
# the test clock (UX-016 criterion 12): a date YYYY-MM-DD in this variable is the day the runs take for theirs, to try
# the first Sunday of the month on demand; nothing else of OmniaCLI reads it
TEST_TODAY = "OMNIACLI_TEST_TODAY"


def test_clock() -> str:
    """The day the test clock says (YYYY-MM-DD), "" when it is not set or not a date."""
    try:
        return datetime.date.fromisoformat(os.environ.get(TEST_TODAY, "")).isoformat()
    except ValueError:
        return ""


def today() -> datetime.date:
    """The day of a run: the test clock's when it says one, else today's."""
    clock = test_clock()
    return datetime.date.fromisoformat(clock) if clock else datetime.date.today()


def test_clock_warning() -> bool:
    """At the start: a warning in the service's log while the test clock is set (the review of 06f5dc1); whether it
    is."""
    clock = test_clock()
    if clock:
        _logger.warning("the test clock %s=%s is set: every schedule's run takes that day for its own", TEST_TODAY,
                        clock)
    return bool(clock)


def first_of_month(day: datetime.date, weekday: int) -> bool:
    """Whether day is the first of its month on weekday (the first Sunday, AD-016 §16.7)."""
    return day.weekday() == weekday and day.day <= 7


@dataclass
class BackupStep:
    # the choices of the backup (Odoo: no_filestore), as the backup dialog posts them
    options: dict = field(default_factory=dict)
    daily: int = DEFAULT_ROTATION["daily"]
    weekly: int = DEFAULT_ROTATION["weekly"]
    monthly: int = DEFAULT_ROTATION["monthly"]
    # a remote destination (destinations.py) each backup is copied to,
    # encrypted, kept there by the same rotation; empty: here only
    destination: str = ""
    # the day of the week (0 Monday ... 6 Sunday) the backup made is also
    # restored for a try (backupcheck.verify); None: never
    verify_weekday: int | None = None
    # the full archive of the instance (instancearchive.py: the backup, the
    # code of its repositories, its configuration) instead of the backup alone
    archive: bool = False


@dataclass
class CopyStep:
    source: LinkSource
    # the choices of the backup there (Odoo: no_filestore) and of the restore
    # here (Odoo: neutralize), as the Copy from link dialog posts them
    backup_options: dict = field(default_factory=dict)
    restore_options: dict = field(default_factory=dict)
    # the zips of the link kept in the instance's backups, the new one
    # included: the older ones are deleted before the new backup starts
    keep_backups: int = DEFAULT_KEEP_BACKUPS


@dataclass
class ScriptStep:
    name: str
    args: str = ""


@dataclass
class Schedule:
    name: str
    instance: str  # server/role
    cron: str
    enabled: bool = True
    user: str = ""  # empty: DEFAULT_USER
    pull: bool = False
    backup: BackupStep | None = None
    copy: CopyStep | None = None
    script: ScriptStep | None = None
    history: int = DEFAULT_HISTORY
    # who is told when a run fails or cannot start: email addresses (the SMTP
    # server of the Options page) and webhook URLs (a JSON {"text": ...}:
    # Slack, Teams, Telegram's sendMessage, ntfy...)
    notify: list[str] = field(default_factory=list)

    @property
    def acting_user(self) -> str:
        return self.user or DEFAULT_USER

    @property
    def steps(self) -> list[str]:
        return [label for label, on in (("backup", self.backup), ("git pull", self.pull),
                                        (f"copy from {self.copy.source.label}" if self.copy else "", self.copy),
                                        (f"script {self.script.name}" if self.script else "", self.script))
                if on]


def check_cron(expr: str, where: str) -> str:
    """A crontab expression of 5 fields (minute hour day month weekday)."""
    expr = " ".join(str(expr or "").split())
    if len(expr.split(" ")) != 5 or not croniter.is_valid(expr):
        raise ConfigError(f"{where}: {expr!r} is not a crontab expression of 5 fields "
                          "(minute hour day-of-month month day-of-week)")
    return expr


def next_runs(expr: str, count: int = 3, now: datetime.datetime | None = None) -> list[datetime.datetime]:
    it = croniter(expr, now or datetime.datetime.now())
    return [it.get_next(datetime.datetime) for _ in range(count)]


def _positive(value, default: int, where: str) -> int:
    try:
        number = int(default if value in (None, "") else value)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: {value!r} is not a number") from None
    if number < 1:
        raise ConfigError(f"{where}: at least 1")
    return number


def _count(value, default: int, where: str) -> int:
    """A number of backups kept, 0 or more."""
    try:
        number = int(default if value in (None, "") else value)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: {value!r} is not a number") from None
    if not 0 <= number <= 1000:
        raise ConfigError(f"{where}: from 0 to 1000")
    return number


def _options(value, where: str) -> dict:
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: a mapping")
    return {str(k): v for k, v in value.items()}


def parse_schedule(name: str, data: dict) -> Schedule:
    where = f"schedules.{name}"
    if not SCHEDULE_NAME.fullmatch(name):
        raise ConfigError(f"{where}: the name is letters, digits and . _ - (at most 64)")
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: a mapping")
    instance = str(data.get("instance") or "").strip()
    server, _, role = instance.partition("/")
    if not SERVER_NAME.fullmatch(server) or role not in ROLES:
        raise ConfigError(f"{where}.instance: server/role, for example erp/test")
    user = str(data.get("user") or "").strip()
    if user and not _USER.fullmatch(user):
        raise ConfigError(f"{where}.user: {user!r} is not a user name")
    backup = None
    if data.get("backup"):
        raw = data["backup"]
        if not isinstance(raw, dict):
            raise ConfigError(f"{where}.backup: a mapping")
        backup = BackupStep(_options(raw.get("options"), f"{where}.backup.options"),
                            *(_count(raw.get(k), DEFAULT_ROTATION[k], f"{where}.backup.{k}")
                              for k in ("daily", "weekly", "monthly")))
        if not (backup.daily or backup.weekly or backup.monthly):
            raise ConfigError(f"{where}.backup: keep at least one backup (days, weeks or months)")
        destination = str(raw.get("destination") or "").strip()
        if destination and not DESTINATION_NAME.fullmatch(destination):
            raise ConfigError(f"{where}.backup.destination: {destination!r} is not the name of a destination")
        backup.destination = destination
        weekday = raw.get("verify_weekday")
        if weekday not in (None, ""):
            if isinstance(weekday, bool) or not str(weekday).isdigit() or not 0 <= int(weekday) <= 6:
                raise ConfigError(f"{where}.backup.verify_weekday: a day of the week, 0 (Monday) to 6 (Sunday)")
            backup.verify_weekday = int(weekday)
        backup.archive = bool(raw.get("archive", False))
    copy = None
    if data.get("copy"):
        raw = data["copy"]
        if not isinstance(raw, dict):
            raise ConfigError(f"{where}.copy: a mapping")
        source = parse_link_source(raw, f"{where}.copy")
        if source is None:
            raise ConfigError(f"{where}.copy.link: '' is not a name of letters, digits and . _ -")
        copy = CopyStep(source,
                        _options(raw.get("backup_options"), f"{where}.copy.backup_options"),
                        _options(raw.get("restore_options"), f"{where}.copy.restore_options"),
                        _positive(raw.get("keep_backups"), DEFAULT_KEEP_BACKUPS, f"{where}.copy.keep_backups"))
    script = None
    if data.get("script"):
        raw = data["script"]
        if not isinstance(raw, dict):
            raise ConfigError(f"{where}.script: a mapping")
        script_name = str(raw.get("name") or "").strip()
        if not SCRIPT_NAME.fullmatch(script_name):
            raise ConfigError(f"{where}.script.name: a .py file of the scripts folder")
        args = str(raw.get("args") or "").strip()
        try:
            shlex.split(args)
        except ValueError as exc:
            raise ConfigError(f"{where}.script.args: {exc}") from None
        script = ScriptStep(script_name, args)
    notify = parse_notify(data.get("notify"), f"{where}.notify")
    schedule = Schedule(
        name=name, instance=instance, cron=check_cron(data.get("cron"), f"{where}.cron"),
        enabled=bool(data.get("enabled", True)), user=user, pull=bool(data.get("pull", False)),
        backup=backup, copy=copy, script=script, history=_positive(data.get("history"), DEFAULT_HISTORY, f"{where}.history"),
        notify=notify,
    )
    if not (schedule.backup or schedule.pull or schedule.copy or schedule.script):
        raise ConfigError(f"{where}: choose at least one step (backup, git pull, copy from link, script)")
    return schedule


def schedule_to_dict(schedule: Schedule) -> dict:
    data = {"instance": schedule.instance, "cron": schedule.cron, "enabled": schedule.enabled}
    if schedule.user:
        data["user"] = schedule.user
    if schedule.backup:
        data["backup"] = {"options": schedule.backup.options, "daily": schedule.backup.daily,
                          "weekly": schedule.backup.weekly, "monthly": schedule.backup.monthly}
        if schedule.backup.destination:
            data["backup"]["destination"] = schedule.backup.destination
        if schedule.backup.archive:
            data["backup"]["archive"] = True
        if schedule.backup.verify_weekday is not None:
            data["backup"]["verify_weekday"] = schedule.backup.verify_weekday
    data["pull"] = schedule.pull
    if schedule.copy:
        data["copy"] = {**schedule.copy.source.to_dict(),
                        "backup_options": schedule.copy.backup_options,
                        "restore_options": schedule.copy.restore_options,
                        "keep_backups": schedule.copy.keep_backups}
    if schedule.script:
        data["script"] = {"name": schedule.script.name, "args": schedule.script.args}
    data["history"] = schedule.history
    if schedule.notify:
        data["notify"] = list(schedule.notify)
    return data


def parse_schedules(data) -> dict[str, Schedule]:
    if not data:
        return {}
    if not isinstance(data, dict):
        raise ConfigError("schedules: a mapping of name: schedule")
    return {str(name): parse_schedule(str(name), item) for name, item in data.items()}


def load_schedules(path: Path) -> dict[str, Schedule]:
    """The schedules file; none yet is no schedules."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        return parse_schedules(data.get("schedules"))
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def save_schedules(path: Path, schedules: dict[str, Schedule]) -> None:
    text = yaml.safe_dump({"schedules": {n: schedule_to_dict(s) for n, s in schedules.items()}},
                          sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# --- the destination of the backups moves from the backup step to the instance (AD-016 §16.1, slice 1) ------------

def _backup_steps_first(schedules: dict[str, Schedule]) -> list[Schedule]:
    """The schedules with a backup step, an instance's automatic backups (backup.<server>.<role>) before the others."""
    def own(sch: Schedule) -> bool:
        return sch.name == "backup." + sch.instance.replace("/", ".")
    return sorted((s for s in schedules.values() if s.backup is not None), key=lambda s: (not own(s), s.name))


def migrate_offsite(settings, schedules: dict[str, Schedule]) -> list[str]:
    """At the first start of this release: every destination of a backup step becomes its instance's choice in
    destinations.yaml (the automatic backups' first, then the other schedules'), since now; the instances moved.
    Done once (destinations.Choices.migrated): from then the backup step holds what mirror_offsite writes there, the
    effective destination, and reading it back as a choice would pin the instances that follow the default."""
    path = settings.destinations_file
    if path is None:
        return []
    choices = destinations.load_choices(path)
    if choices.migrated:
        return []
    moved = []
    staging = destinations.staging_servers(settings)
    for sch in _backup_steps_first(schedules):
        # a test's or a staging's has no copy (D-N3), an instance not here none either: no choice nobody could take
        # back, that would keep its destination from being deleted
        server, _, role = sch.instance.partition("/")
        if role != "production" or server in staging or settings.instance(server, role) is None:
            continue
        if sch.backup.destination and sch.instance not in choices.instances:
            choices.instances[sch.instance] = {"destination": sch.backup.destination, "since": destinations.now()}
            moved.append(sch.instance)
    if not moved and not path.exists():
        # nothing to carry and no file: the first choice made writes the mark (destinations.save_choices)
        return []
    destinations.save_choices(path, choices)
    return moved


def mirror_offsite(settings, schedules: dict[str, Schedule]) -> dict[str, Schedule] | None:
    """The schedules with each backup step's destination the effective one of its instance (none for a test or a
    staging), or None when every one says it already. Until slice 8 + 14 days (AD-016 §9): the release before this one
    reads only that, so going back to it copies where this one copies."""
    try:
        found = destinations.load_destinations(settings.destinations_file) if settings.destinations_file else {}
    except ConfigError:
        return None
    choices = destinations.load_choices(settings.destinations_file)
    staging = destinations.staging_servers(settings)
    updated, changed = dict(schedules), False
    for name, sch in schedules.items():
        if sch.backup is None:
            continue
        server, _, role = sch.instance.partition("/")
        srv = settings.servers.get(server)
        instance = srv.instances.get(role) if srv is not None else None
        if instance is None or instance.key != sch.instance:
            # not (or not yet) an instance of this machine by that name: its step stays as it is
            continue
        name_now = destinations.effective(settings, instance, found, choices, staging).name
        if name_now != sch.backup.destination:
            updated[name] = dataclasses.replace(sch, backup=dataclasses.replace(sch.backup, destination=name_now))
            changed = True
    return updated if changed else None


def list_scripts(folder: Path) -> list[str]:
    """The .py files directly in the scripts folder."""
    try:
        return sorted(p.name for p in folder.iterdir() if p.is_file() and SCRIPT_NAME.fullmatch(p.name))
    except OSError:
        return []


def prune_backups(job: Job, folder: Path, link: str, keep: int) -> None:
    """Delete the oldest zips brought from link (<link>_*.zip) in folder, so
    that the new one makes keep."""
    found = sorted((p for p in folder.glob(f"{link}_*.zip") if p.is_file()), key=lambda p: p.stat().st_mtime)
    for path in found[:max(0, len(found) - (keep - 1))]:
        job.log(f"--- delete the old backup {path.name} (keep {keep} from {link})")
        path.unlink(missing_ok=True)


def rotation_kept(times: dict, daily: int, weekly: int, monthly: int) -> set:
    """Of {item: datetime}, the ones a rotation keeps: the newest of each of
    the last daily days, weekly weeks (ISO) and monthly months that have
    one."""
    kept = set()
    newest_first = sorted(times, key=lambda item: times[item], reverse=True)
    for count, period in ((daily, lambda t: t.date()), (weekly, lambda t: t.isocalendar()[:2]),
                          (monthly, lambda t: (t.year, t.month))):
        seen = set()
        for item in newest_first:
            key = period(times[item])
            if key not in seen and len(seen) < count:
                seen.add(key)
                kept.add(item)
    return kept


def rotate_backups(job: Job, folder: Path, step: BackupStep) -> None:
    """The scheduled backups of the folder the rotation does not keep, deleted."""
    found = {p: datetime.datetime.fromtimestamp(p.stat().st_mtime)
             for p in folder.glob(f"{SCHEDULED_PREFIX}*.zip") if p.is_file()}
    kept = rotation_kept(found, step.daily, step.weekly, step.monthly)
    for path in sorted(set(found) - kept, key=lambda p: found[p]):
        job.log(f"--- delete {path.name}: out of the rotation ({step.daily} days, {step.weekly} weeks, "
                f"{step.monthly} months)")
        path.unlink(missing_ok=True)


async def scheduled_backup(job: Job, instance, folder: Path, step: BackupStep) -> Path:
    """The instance's backup, named as a scheduled one, then the rotation."""
    made = await (instancearchive.make(job, instance, folder, dict(step.options)) if step.archive
                  else ops.backup_into(job, instance, folder, dict(step.options)))
    dest = made.with_name(SCHEDULED_PREFIX + made.name)
    os.replace(made, dest)
    backupcheck.rename(folder, made.name, dest.name)
    job.log(f"Backup {dest.name} ({dest.stat().st_size} bytes)")
    rotate_backups(job, folder, step)
    return dest


# where the copy of a script another user runs is put: that user may not
# enter OmniaCLI's own folder (/var/lib/omniacli, mode 750)
SCRIPT_STAGING = Path("/var/tmp")


async def run_script(job: Job, instance, folder: Path, step: ScriptStep) -> None:
    """The script with the python the instance's plugin gives (Odoo: its
    venv's, as its run_as user), the instance's facts in OMNIACLI_* variables,
    in its first repository's folder. A non-zero exit fails the job."""
    path = folder / step.name
    if not SCRIPT_NAME.fullmatch(step.name) or not path.is_file():
        raise JobFailed(f"no script {step.name} in {folder}")
    python, run_as, base = instance.plugin.script_runner(instance)
    variables = {"OMNIACLI_SERVER": instance.server, "OMNIACLI_ROLE": instance.role,
                 "OMNIACLI_REPOSITORIES": json.dumps({r.name: str(r.path) for r in instance.repositories}),
                 **instance.plugin.script_env(instance)}
    env = {**base, **variables}
    cwd = instance.repositories[0].path if instance.repositories else None
    job.log(f"--- script {step.name}" + (f" as {run_as}" if run_as else ""))
    staging = None
    try:
        script = path
        if run_as:
            staging = Path(tempfile.mkdtemp(prefix="omniacli-script-", dir=SCRIPT_STAGING))
            staging.chmod(0o755)
            script = staging / step.name
            shutil.copyfile(path, script)
            script.chmod(0o644)
            # sudo resets the environment: the variables go on its command
            # line (sudoers needs SETENV, as for PYTHONPATH)
            extra = [f"{k}={v}" for k, v in variables.items()]
            if env.get("PYTHONPATH"):
                extra.insert(0, f"PYTHONPATH={env['PYTHONPATH']}")
            cmd = ["sudo", "-n", "-u", run_as, *extra, python, script, *shlex.split(step.args)]
        else:
            cmd = [python, script, *shlex.split(step.args)]
        await ops.run(job, cmd, cwd=cwd, env=env)
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


class ScheduleHistory:
    """The last runs of each schedule: {name: [{time, trigger, job, status,
    message}]}, newest first, in a JSON file."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data: dict[str, list[dict]] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def add(self, schedule: Schedule, entry: dict) -> None:
        runs = self.data.setdefault(schedule.name, [])
        runs.insert(0, entry)
        del runs[schedule.history:]
        self._save()

    def runs(self, name: str, jobs: JobManager) -> list[dict]:
        """The runs, with the status of their jobs now (kept once finished). A run whose backup was copied off site by
        a job of its own (offsite.py) has the worse of the two (AD-016 §16.2): a copy that failed fails the row, and
        "offsite" says it was the copy; a copy still running leaves the run's own status."""
        changed = False
        for entry in self.data.get(name, []):
            job = jobs.get(entry.get("job") or "")
            if not entry.get("copy"):
                if job is not None and entry.get("status") != job.status:
                    entry["status"], entry["message"] = job.status, job.error or entry.get("message", "")
                    changed = changed or job.status in FINISHED
                continue
            own, own_message = entry.get("own_status", entry.get("status")), entry.get("own_message", "")
            if job is not None and own != job.status:
                own, own_message = job.status, job.error or own_message
            copy = jobs.get(entry["copy"])
            if copy is not None and copy.status in FINISHED:
                entry["copy_status"], entry["copy_error"] = copy.status, copy.error or ""
            status, message = own, own_message
            # a copy interrupted by a stop of OmniaCLI is not an outcome: the round copies again (recopied)
            if own == SUCCESS and entry.get("copy_status") not in (None, SUCCESS, INTERRUPTED):
                status, message = FAILED, (f"Off-site copy failed: {entry['copy_error']}" if entry.get("copy_error")
                                           else "Off-site copy failed")
            # the restore try of the first Sunday, a job of its own after the copy (AD-016 §16.7): its failure is the
            # run's, as when the run tried the file itself
            trial = jobs.get(entry.get("trial") or "")
            if trial is not None and trial.status in FINISHED:
                entry["trial_status"], entry["trial_error"] = trial.status, trial.error or ""
                entry["trial_copy"] = bool(isinstance(trial.result, dict) and trial.result.get("offsite_try_from"))
            if status == SUCCESS and entry.get("trial_status") == FAILED:
                what = "Restore try from the off-site copy failed" if entry.get("trial_copy") else "Restore try failed"
                status, message = FAILED, f"{what}: {entry['trial_error']}" if entry.get("trial_error") else what
            found = {"own_status": own, "own_message": own_message, "status": status, "message": message,
                     "offsite": status != own}
            if any(entry.get(k) != v for k, v in found.items()):
                entry.update(found)
                changed = changed or status in FINISHED
        if changed:
            self._save()
        return self.data.get(name, [])

    def recopied(self, old: str, new: str) -> None:
        """The copy of a run's backup made again in a new job (the first interrupted, or tried again): the row follows
        the new one."""
        changed = False
        for runs in self.data.values():
            for entry in runs:
                if entry.get("copy") == old:
                    entry["copy"] = new
                    entry.pop("copy_status", None)
                    entry.pop("copy_error", None)
                    changed = True
        if changed:
            self._save()

    def copied(self, job_id: str, copy_id: str) -> None:
        """The off-site copy of the backup a run's job made (offsite.OffsiteQueue): the run's row takes its outcome."""
        for runs in self.data.values():
            for entry in runs:
                if entry.get("job") == job_id and not entry.get("copy"):
                    entry["copy"] = copy_id
                    self._save()
                    return

    def from_copy(self, job_id: str, day: str) -> None:
        """The run of job_id asked the try of the first Sunday (day) from the copy."""
        for runs in self.data.values():
            for entry in runs:
                if entry.get("job") == job_id:
                    entry["from_copy"] = day
                    self._save()
                    return

    def from_copy_on(self, name: str, day: str) -> bool:
        """Whether a run of the schedule name asked the try from the copy on day."""
        return any(entry.get("from_copy") == day for entry in self.data.get(name, []))

    def tried(self, job_id: str, trial_id: str) -> None:
        """The restore try from the off-site copy of the backup a run's job made (the first Sunday): the run's row
        takes its outcome; a try made again (interrupted by a restart) replaces it."""
        for runs in self.data.values():
            for entry in runs:
                if entry.get("job") == job_id:
                    entry["trial"] = trial_id
                    for key in ("trial_status", "trial_error", "trial_copy"):
                        entry.pop(key, None)
                    self._save()
                    return

    def keep_only(self, names) -> None:
        if set(self.data) - set(names):
            self.data = {n: r for n, r in self.data.items() if n in names}
            self._save()

    def rename(self, old: str, new: str) -> None:
        if old in self.data:
            self.data[new] = self.data.pop(old)
            self._save()

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self.data), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            _logger.warning("Cannot write %s: %s", self.path, exc)


class Scheduler:
    """Fires each enabled schedule at the minutes its crontab matches. A run
    missed while OmniaCLI was stopped is not made up; one that finds a job
    on its instance is skipped."""

    def __init__(self, settings, jobs: JobManager, link_clients, history: ScheduleHistory, consumers=None):
        self.settings = settings
        self.jobs = jobs
        self.link_clients = link_clients
        self.history = history
        # manual_only(instance): a production, updated by hand only (app.py); none by default
        self.manual_only = lambda instance: False
        # from_copy(job, instance, backup) -> how the run names the destination whose copy of backup the restore try of
        # the first Sunday reads, after the copy (offsite.OffsiteQueue.sunday); "": none, the file here is tried
        self.from_copy = lambda job, instance, made: ""
        # the puller connections (consumer.Consumers): a copy from a puller
        self.consumers = consumers
        self.schedules: dict[str, Schedule] = {}
        self._task: asyncio.Task | None = None
        # the notices being sent of runs that did not start
        self._telling: set[asyncio.Task] = set()

    def load(self) -> None:
        self.schedules = load_schedules(self.settings.schedules_file)

    def start(self) -> None:
        test_clock_warning()
        self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        last = None
        while True:
            now = datetime.datetime.now()
            minute = now.replace(second=0, microsecond=0)
            # each minute once, however early a sleep ends
            due = [] if minute == last else list(self.schedules.values())
            last = minute
            for schedule in due:
                try:
                    if schedule.enabled and croniter.match(schedule.cron, minute):
                        self.fire(schedule, "cron")
                except Exception:  # noqa: BLE001 - the loop must survive
                    _logger.exception("Schedule %s crashed", schedule.name)
            # just past the next minute
            await asyncio.sleep(60 - now.second - now.microsecond / 1e6 + 0.5)

    def instance_of(self, schedule: Schedule):
        server, _, role = schedule.instance.partition("/")
        srv = self.settings.servers.get(server)
        if srv is None or not srv.active:
            return None
        return srv.instances.get(role)

    def fire(self, schedule: Schedule, trigger: str) -> Job | None:
        """Start the schedule's job now; None (and a history entry saying
        why) when it cannot start."""
        stamp = datetime.datetime.now().isoformat(timespec="seconds")
        instance = self.instance_of(schedule)
        problem = None
        if instance is None:
            problem = f"no live instance {schedule.instance}"
        elif self.jobs.is_busy(instance.key):
            problem = "skipped: another job is running on the instance"
        elif schedule.backup and not instance.plugin.has_backup:
            problem = f"{instance.plugin.label} has no backup"
        elif schedule.copy and not instance.plugin.has_restore:
            problem = f"{instance.plugin.label} cannot restore a database"
        elif schedule.copy and schedule.copy.source.is_puller:
            if schedule.copy.source.link not in self.settings.connections:
                problem = f"no puller connection {schedule.copy.source.link}: add it on the Pullers page"
        elif schedule.copy and schedule.copy.source.link not in self.settings.link_targets:
            problem = f"no link {schedule.copy.source.link}: add it on the Links page"
        if problem:
            self.history.add(schedule, {"time": stamp, "trigger": trigger, "job": None,
                                        "status": "skipped", "message": problem})
            if schedule.notify and trigger == "cron":
                task = asyncio.get_running_loop().create_task(
                    self.tell(schedule, f"did not start on {schedule.instance}", problem))
                self._telling.add(task)
                task.add_done_callback(self._telling.discard)
            return None
        job = self.jobs.submit(f"Schedule {schedule.name} on {instance.key} ({', '.join(schedule.steps)})",
                               [instance.key], f"schedule {schedule.name} ({schedule.acting_user})",
                               lambda job: self.run_and_tell(job, schedule, instance))
        self.history.add(schedule, {"time": stamp, "trigger": trigger, "job": job.id,
                                    "status": job.status, "message": ""})
        return job

    async def tell(self, schedule: Schedule, what: str, detail: str) -> list[str]:
        """The schedule's notify told: the problems of sending, if any."""
        subject = f"OmniaCLI {socket.gethostname()}: schedule {schedule.name} {what}"
        return await notify.send(self.settings.options, schedule.notify, subject, detail,
                                 event={"event": "schedule.failed", "level": "critical", "schedule": schedule.name,
                                        "instance": schedule.instance})

    async def run_and_tell(self, job: Job, schedule: Schedule, instance) -> None:
        """run; when it fails, the schedule's notify told (and the job's log says so)."""
        try:
            await self.run(job, schedule, instance)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if schedule.notify:
                problems = await self.tell(schedule, f"failed on {instance.key}",
                                           f"{exc}\n\nJob {job.id}: {job.title}")
                job.log("--- notified: " + ", ".join(schedule.notify) if not problems
                        else "--- not notified: " + "; ".join(problems))
            raise

    async def run(self, job: Job, schedule: Schedule, instance) -> None:
        folder = self.settings.backup_dir / instance.server / instance.role
        if test_clock():
            job.log(f"--- test clock: {test_clock()}")
        if schedule.backup:
            made = await scheduled_backup(job, instance, folder, schedule.backup)
            step = schedule.backup
            # its off-site copy is a job of its own (offsite.py, AD-016 §16.2), started at the end of this one: the
            # instance is not held while it copies, and the Git pull of this schedule does not wait for it
            day = today()
            if step.verify_weekday is not None and day.weekday() == step.verify_weekday \
                    and instance.plugin.has_verify:
                # the first one of the month the try is from the copy off site, by a job of its own after the copy
                # came (AD-016 §16.7); without a copy to make, on the file here as the other weeks
                # once a day: a crontab that fires several times that Sunday tries the file here the other times
                said = self.from_copy(job, instance, made) if first_of_month(day, step.verify_weekday) and \
                    not self.history.from_copy_on(schedule.name, day.isoformat()) else ""
                if said:
                    self.history.from_copy(job.id, day.isoformat())
                    job.log(f"--- Restore try from the copy in {said}: after its copy")
                else:
                    await backupcheck.verify(job, instance, made)
        stopped = deploys.paused(deploys.folder_of(self.settings), instance.key) if schedule.pull else None
        if schedule.pull and self.manual_only(instance):
            stopped = {"by": "", "at": ""}
            job.warn(f"{instance.key} is a production, updated by hand only: the Git pull of this schedule is skipped")
        elif stopped:
            job.log(f"--- Git pull skipped: the CI of {instance.key} is off "
                    f"(by {stopped.get('by') or '?'} since {stopped.get('at') or '?'})")
        if schedule.pull and not schedule.copy and not stopped:
            # as the auto update: the module update and the restart only when
            # something new came (after a backup of its own step, no other)
            await ops.pull_restart(job, instance, only_if_changed=True,
                                   backup_folder=None if schedule.backup else folder)
        elif schedule.pull and not stopped:
            # the restore that follows updates the modules and starts it
            await ops.pull(job, instance)
        if schedule.copy:
            await self._copy(job, schedule.copy, instance, schedule.acting_user)
        if schedule.script:
            await run_script(job, instance, self.settings.scripts_dir, schedule.script)

    async def _copy(self, job: Job, step: CopyStep, instance, user: str) -> None:
        if step.source.is_puller:
            await self._copy_puller(job, step, instance, user)
            return
        link = self.settings.link_targets.get(step.source.link)
        if link is None:
            raise JobFailed(f"no link {step.source.link}: add it on the Links page")
        folder = self.settings.backup_dir / instance.server / instance.role
        if folder.is_dir():
            prune_backups(job, folder, link.name, step.keep_backups)
        headers = link_headers(link, user, LINK_ROLE)
        progress = job.result["progress"] = {
            "steps": [{"id": "backup", "label": "Backup", "where": link.name},
                      {"id": "download", "label": "Transfer", "where": f"{link.name} → here"},
                      {"id": "restore", "label": "Restore", "where": instance.key}],
            "step": "backup", "done": 0, "total": 0,
        }
        dest = await linkcopy.fetch_backup(job, self.link_clients.client(link), link, headers, step.source,
                                           "", folder, progress, step.backup_options)
        progress["step"] = "restore"
        await restore_fetched(job, instance, dest, step.restore_options)

    async def _copy_puller(self, job: Job, step: CopyStep, instance, user: str) -> None:
        """The copy from a puller connection: a backup there, through the relay."""
        from .consumer import copy_steps

        connection = self.settings.connections.get(step.source.link)
        if connection is None or self.consumers is None:
            raise JobFailed(f"no puller connection {step.source.link}: add it on the Pullers page")
        folder = self.settings.backup_dir / instance.server / instance.role
        if folder.is_dir():
            prune_backups(job, folder, connection.name, step.keep_backups)
        progress = job.result["progress"] = {"steps": copy_steps(connection, instance.key), "step": "backup",
                                             "done": 0, "total": 0}
        dest = await self.consumers.fetch_backup(job, connection.name, folder, progress, step.backup_options, user)
        progress["step"] = "restore"
        await restore_fetched(job, instance, dest, step.restore_options)
