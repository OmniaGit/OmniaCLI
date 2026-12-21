# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the Server's actions would do now, nothing changed (a git fetch
apart, as the pull's own dialog does): each adds its lines to out."""

from __future__ import annotations

import asyncio
import re
import shutil

from ... import ops, serverops
from ...jobs import Job, JobFailed
from ...ops import capture
from ..api import Context, Simulation

GB = 1024 ** 3


def _size(n) -> str:
    return "?" if n is None else f"{n / GB:.1f} GB" if n >= GB / 10 else f"{n / 1024 ** 2:.1f} MB"


def _quiet() -> Job:
    return Job(id="simulation", title="", instances=[], source="")


def _waits(ctx: Context, instances, out: Simulation) -> None:
    for instance in instances:
        running = ctx.services["servers"].jobs.running_on(instance.key)
        if running:
            out.warn(f"It waits for the job running on {instance.key}: {running.title}")


# --- the service -------------------------------------------------------------


async def _can_start(instance, out: Simulation) -> None:
    try:
        await instance.plugin.before_start(instance)
    except JobFailed as exc:
        out.stop(str(exc))


async def start(ctx: Context, instance, values: dict, out: Simulation) -> None:
    _waits(ctx, [instance], out)
    state = await ctx.services["servers"].state(instance)
    if state == "running":
        out.ok(f"{instance.key} is running already")
        return
    await _can_start(instance, out)
    if out.possible:
        out.ok(f"{instance.key} is {state}: it is started")


async def stop(ctx: Context, instance, values: dict, out: Simulation) -> None:
    _waits(ctx, [instance], out)
    state = await ctx.services["servers"].state(instance)
    if state == "stopped":
        out.ok(f"{instance.key} is stopped already")
    else:
        out.warn(f"{instance.key} is {state}: who is using it is cut off until it is started again")


async def restart(ctx: Context, instance, values: dict, out: Simulation) -> None:
    _waits(ctx, [instance], out)
    await _can_start(instance, out)
    if not out.possible:
        return
    state = await ctx.services["servers"].state(instance)
    out.ok(f"{instance.key} is {state}: it is " + ("started" if state == "stopped" else "restarted"))


# --- the code ----------------------------------------------------------------


async def pull(ctx: Context, instance, values: dict, out: Simulation, restarts: bool = False) -> bool:
    """True when something would come."""
    only = set(values.get("repositories") or []) or None
    service = ctx.services["servers"]
    _waits(ctx, [instance], out)
    asked = [r for r in instance.repositories if only is None or r.name in only]

    async def ready(repo) -> str:
        if not repo.path.is_dir():
            return ""  # the preview says it
        job = _quiet()
        try:
            await ops.ensure_ready(job, repo, keep_changes=instance.keeps_local_changes)
        except JobFailed as exc:
            return str(exc)
        return ""
    problems, rows = await asyncio.gather(asyncio.gather(*(ready(r) for r in asked)), ops.pull_preview(instance))
    for problem in filter(None, problems):
        out.stop(problem)
    comes = False
    names = {r.name for r in asked} | ({ops.PACKAGE_CHOICE} if only is None or ops.PACKAGE_CHOICE in only else set())
    for row in rows:
        if row["name"] not in names:
            continue
        if row["error"]:
            out.stop(f"{row['label']}: {row['error']}")
        elif row["name"] == ops.PACKAGE_CHOICE:
            comes = comes or bool(row["pending"])
            out.ok(f"{row['label']}: " + ("a new one is installed" if row["pending"] else "the published one"))
        else:
            comes = comes or bool(row["pending"])
            out.ok(f"{row['label']} ({row['branch']}): "
                   + (f"{row['pending']} commits to pull" if row["pending"] else "up to date"))
    for others, paths in service.sharing(instance, only).items():
        out.warn(f"{', '.join(p.name for p in paths)}: the same folder" + ("s" if len(paths) > 1 else "")
                 + f" as {', '.join(others)}, which get the new commits too at their next restart")
    if comes and not restarts:
        out.warn(f"{instance.key} runs the new code after a restart")
    return comes


async def pull_restart(ctx: Context, instance, values: dict, out: Simulation) -> None:
    await pull(ctx, instance, values, out, restarts=True)
    if out.possible:
        out.later(f"What {instance.plugin.label} does after a pull (Odoo: the changed modules updated)")
        await _can_start(instance, out)
        if out.possible:
            out.ok(f"{instance.key} is restarted")


def _conflicts(merge_tree: str) -> list[str]:
    """The files git merge-tree leaves with conflict marks."""
    found, name = [], ""
    for line in merge_tree.splitlines():
        kept = re.match(r"  (?:base|our|their|result|merged) +\d+ [0-9a-f]+ (.+)", line)
        if kept:
            name = kept[1]
        elif line.startswith("+<<<<<<<") and name and name not in found:
            found.append(name)
    return found


async def merge(ctx: Context, server, values: dict, out: Simulation) -> None:
    settings = ctx.services["servers"].settings
    srv = settings.paired(server.name)
    production, test = srv.production, srv.test
    _waits(ctx, [production, test], out)
    missing = [r.name for r in test.repositories if production.repository(r.name) is None]
    if missing:
        out.stop(f"{production.key} has no repository {', '.join(missing)}: add it to production first")
        return
    if production.plugin.has_backup:
        out.ok(f"A backup of {production.key} first")
        await backup(ctx, production, {}, out, waits=False)
    else:
        out.warn(f"No backup: {production.plugin.label} has none")

    async def one(tested) -> list[tuple[str, str]]:
        repo = production.repository(tested.name)
        try:
            await ops.ensure_ready(_quiet(), repo)
            if await ops.git(tested, "status", "--porcelain", "--untracked-files=no"):
                return [("stop", f"{tested.name}: the test copy has changes not committed")]
            commit = await ops.git(tested, "rev-parse", "HEAD")
            # every branch, as the merge does; FETCH_HEAD of a fetch of all is not one branch
            code, said = await capture(repo.git("fetch", repo.remote), cwd=repo.path, timeout=300)
            if code:
                return [("stop", f"{repo.name}: git fetch failed: {said.splitlines()[-1] if said else code}")]
            code, _ = await capture(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=repo.path)
            if code:
                return [("stop", f"{repo.name}: the tested commit {commit[:10]} is not on {repo.remote}: push the "
                                 "test branch first")]
            onto = f"refs/remotes/{repo.remote}/{repo.branch}"
            code, _ = await capture(["git", "merge-base", "--is-ancestor", "HEAD", onto], cwd=repo.path)
            if code:
                out_there = await ops.git(repo, "log", "--format=%h %s", f"{onto}..HEAD")
                if await ops.git(repo, "rev-list", "--count", f"HEAD..{onto}") != "0":
                    return [("stop", f"{repo.name}: production's {repo.branch} went two ways, here and on "
                                     f"{repo.remote}")]
                lines = [("warn", f"{repo.name}: production has {len(out_there.splitlines())} commits not pushed: "
                                  "they are pushed too")]
                onto = "HEAD"
            else:
                lines = []
            coming = (await ops.git(repo, "log", "--format=%h %cs %an: %s", f"{onto}..{commit}")).splitlines()
            if not coming:
                return [*lines, ("ok", f"{repo.name}: nothing new for {repo.branch}")]
            lines.append(("ok", f"{repo.name}: {len(coming)} commits into {repo.branch}, and pushed"))
            lines += [("ok", f"  {line}") for line in coming[:15]]
            base = await ops.git(repo, "merge-base", onto, commit)
            files = _conflicts(await ops.git(repo, "merge-tree", base, onto, commit))
            if files:
                lines.append(("stop", f"{repo.name}: conflict in {', '.join(files)}"))
            return lines
        except JobFailed as exc:
            return [("stop", str(exc))]
    for lines in await asyncio.gather(*(one(r) for r in test.repositories)):
        out.lines += lines
    if out.possible:
        out.later(f"What {production.plugin.label} does after a pull, then the restart of {production.key}")


# --- the data ----------------------------------------------------------------


async def backup(ctx: Context, instance, values: dict, out: Simulation, waits: bool = True) -> None:
    settings = ctx.services["servers"].settings
    if waits:
        _waits(ctx, [instance], out)
    folder = serverops.backup_folder(settings, instance)
    there = folder
    while not there.exists():
        there = there.parent
    free = shutil.disk_usage(there).free
    try:
        found = await instance.plugin.backup_estimate(instance)
    except JobFailed as exc:
        out.later(f"How big it is: {exc}")
    else:
        parts = [f"the database {_size(found.get('database'))}"]
        files_off = found.get("files_off")
        if found.get("files") is not None:
            left_out = files_off and values.get(files_off)
            parts.append("without the files" if left_out else f"the files {_size(found['files'])}")
        out.ok(f"On disk now: {', '.join(parts)} (the backup is compressed)")
        if (found.get("database") or 0) > free:
            out.warn("The database is bigger than the free space: the backup may not fit")
    out.ok(f"Kept in {folder}, {_size(free)} free there")


def _replaced(instance, out: Simulation) -> None:
    out.warn(f"The database of {instance.key} is replaced: what is in it now is lost, unless a backup has it")


async def restore(ctx: Context, instance, values: dict, out: Simulation) -> None:
    _waits(ctx, [instance], out)
    path = serverops.backup_folder(ctx.services["servers"].settings, instance) / values["backup"]
    out.ok(f"{path.name}, {_size(path.stat().st_size)}, fits {instance.key}")
    _replaced(instance, out)


async def from_link(ctx: Context, instance, values: dict, out: Simulation) -> None:
    _waits(ctx, [instance], out)
    name = str(values.get("backup") or "")
    out.later(f"{name or 'A new backup'} of {instance.from_link.label}: whether it answers and has it is seen "
              "when it runs")
    _replaced(instance, out)


async def recreate(ctx: Context, server, values: dict, out: Simulation) -> None:
    demo = server.demo
    _waits(ctx, [server.test], out)
    out.warn(f"The demo database of {server.name} is deleted with its files")
    out.ok(f"A new one with {', '.join(demo.modules) or 'no module'}, "
           + ("with" if demo.demo_data else "without") + " demo data")


# --- the plugins' own ----------------------------------------------------------


async def plugin(ctx: Context, target, action, out: Simulation) -> None:
    instances = target.instances.values() if hasattr(target, "instances") else [target]
    _waits(ctx, instances, out)
    question = action.confirm_of(target)
    if question:
        out.warn(question)
    out.later(f"{action.label}: its plugin does not say before what it would do")
