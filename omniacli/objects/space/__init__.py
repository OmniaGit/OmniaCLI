# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Space: a folder of OmniaCLI that machines and users reach, each with
its access, synced with linked OmniaCLIs. It is kept where the machines'
shared spaces always were (vmshares.py), and what is done to it is
spaceops.Spaces'."""

from __future__ import annotations

import asyncio

from ... import sharesync, vmshares
from ...sharefiles import FileRefused, a_file, delete, parts
from ...spaceops import SpaceRefused, Spaces, tree_size
from ...vmshares import BOTH, READ, RECEIVE, SEND, WRITE, Share
from .. import api
from ..api import (Action, ActionRefused, ConfigError, Context, Field, JobFailed, Listed, ListedType, Port, Table,
                   View)

ACCESS = ((READ, "read"), (WRITE, "read and write"))
WAYS = ((BOTH, "both ways"), (SEND, "send only"), (RECEIVE, "receive only"))
LETTERS = (("", "none"), *((x, f"{x}:") for x in vmshares.LETTERS))
# the files a Check names, of each kind
SHOWN = 8


def _spaces(ctx: Context) -> Spaces:
    return ctx.services["spaces"]


def _asked(call, *args):
    """What call gives; what it refuses as an action's refusal."""
    try:
        return call(*args)
    except (SpaceRefused, FileRefused) as exc:
        raise ActionRefused(str(exc)) from None


async def _in_thread(call, *args):
    return await asyncio.to_thread(_asked, call, *args)


def _some(names: list[str]) -> str:
    return ", ".join(names[:SHOWN]) + (f" and {len(names) - SHOWN} more" if len(names) > SHOWN else "")


def _size(size: int) -> str:
    return f"{size / (1 << 30):.1f} GB" if size >= 1 << 30 else f"{size / (1 << 20):.1f} MB"


def _writes(ctx: Context, name: str) -> None:
    """Who asks writes in the space, whatever the action's own role."""
    _asked(_spaces(ctx).allow, ctx.caller, name, WRITE)


# --- sync ---------------------------------------------------------------------


async def _sync_params(ctx: Context, share: Share) -> list[Field]:
    return [Field("link", "With", kind="select", required=True, choices=tuple((n, n) for n in share.links)),
            Field("path", "Only the folder", placeholder="empty: the whole space")]


def _under(values: dict) -> str:
    return "/".join(_asked(parts, values.get("path") or ""))


async def _sync(ctx: Context, share: Share, values: dict, source: str, wrap):
    _writes(ctx, share.name)
    [link] = _asked(_spaces(ctx).links, share.name, values["link"])
    return _spaces(ctx).sync_job(share.name, link, source, ctx.caller.name, _under(values), wrap)


async def _sync_would(ctx: Context, share: Share, values: dict) -> api.Simulation:
    _writes(ctx, share.name)
    out, way = api.Simulation(), share.direction(values["link"])
    [link] = _asked(_spaces(ctx).links, share.name, values["link"])
    try:
        found = await _spaces(ctx).would_sync(share.name, link, ctx.caller.name, _under(values))
    except FileRefused as exc:
        raise ActionRefused(str(exc)) from None
    if found.pop("", None):
        out.warn(f"{link.name} has no space {share.name}: it is made there, and seen by no machine nor user "
                 "until its admin says so")
    for status, text, stopped in ((sharesync.SEND, "sent", way == RECEIVE),
                                  (sharesync.RECEIVE, "received", way == SEND)):
        names = found.get(status, [])
        if names and stopped:
            out.warn(f"{len(names)} files are not {text}, the sync goes one way: {_some(names)}")
        elif names:
            out.ok(f"{len(names)} files {text}: {_some(names)}")
    conflicts = found.get(sharesync.CONFLICT, [])
    if conflicts:
        out.warn(f"{len(conflicts)} files changed on both sides, both versions are kept here: {_some(conflicts)}")
    for status, where in ((sharesync.HERE, "here"), (sharesync.THERE, f"on {link.name}")):
        names = found.get(status, [])
        if names:
            out.ok(f"{len(names)} files are only {where}, deleted on the other side: they stay so")
    if not out.lines:
        out.ok("Nothing to sync: the files are the same")
    return out


# --- copy to another space, delete ----------------------------------------------


async def _copy_params(ctx: Context, share: Share) -> list[Field]:
    spaces = _spaces(ctx)
    others = [n for n, s in sorted(spaces.load().shares.items())
              if n != share.name and ctx.caller is not None and spaces.right(ctx.caller, s) == WRITE]
    return [Field("path", "File or folder", placeholder="empty: the whole space"),
            Field("to", "To the space", kind="select", required=True, choices=tuple((n, n) for n in others)),
            Field("folder", "In its folder", placeholder="empty: the space itself"),
            Field("replace", "Replace the files that differ there", kind="checkbox")]


async def _plan(ctx: Context, share: Share, values: dict):
    """The plan of the copy, and why it cannot be made ("": it can)."""
    spaces = _spaces(ctx)
    _asked(spaces.allow, ctx.caller, share.name)
    _writes(ctx, values["to"])
    for name, path in ((share.name, values["path"]), (values["to"], values["folder"])):
        _asked(spaces.way, ctx.caller, name, path)
    plan = await _in_thread(spaces.plan_copy, share.name, values["path"], values["to"], values["folder"])
    why = ""
    if plan.different and not values["replace"]:
        why = (f"{len(plan.different)} files are different in {values['to']} and are not replaced: "
               + _some(plan.different))
    elif plan.files:
        why = await asyncio.to_thread(spaces.room, _asked(spaces.share, values["to"]), plan.size,
                                      _asked(spaces.root, values["to"]))
    return plan, why


async def _copy(ctx: Context, job, share: Share, values: dict) -> dict:
    plan, why = await _plan(ctx, share, values)
    if why:
        raise JobFailed(why)
    try:
        done = await asyncio.to_thread(_spaces(ctx).copy, job, plan, values["to"])
    except (OSError, FileRefused) as exc:
        raise JobFailed(str(exc)) from None
    job.log(f"--- {len(done)} files copied, {plan.same} there already")
    return {"files": [f"{values['to']}/{rel}" for rel in done]}


async def _copy_would(ctx: Context, share: Share, values: dict) -> api.Simulation:
    out = api.Simulation()
    plan, why = await _plan(ctx, share, values)
    if plan.files:
        names = [rel for rel, _ in plan.files]
        out.ok(f"{len(names)} files ({_size(plan.size)}) to {values['to']}: {_some(names)}")
    if plan.same:
        out.ok(f"{plan.same} files are there already, the same")
    if not plan.files and not plan.same:
        out.warn("There is no file to copy")
    if why:
        out.stop(why)
    elif plan.different:
        out.warn(f"{len(plan.different)} files there are replaced: {_some(plan.different)}")
    out.outputs["files"] = [f"{values['to']}/{rel}" for rel, _ in plan.files]
    return out


async def _copy_locks(ctx: Context, share: Share, values: dict) -> list[str]:
    return [Spaces.key(share.name), Spaces.key(values["to"])]


def _the_file(ctx: Context, share: Share, values: dict):
    _writes(ctx, share.name)
    root = _asked(_spaces(ctx).way, ctx.caller, share.name, values["path"])
    return root, _asked(a_file, root, values["path"])


async def _delete(ctx: Context, job, share: Share, values: dict) -> dict:
    root, _ = _the_file(ctx, share, values)
    try:
        await asyncio.to_thread(delete, root, values["path"])
    except (OSError, FileRefused) as exc:
        raise JobFailed(str(exc)) from None
    job.log(f"--- {values['path']} deleted from {share.name}")
    return {}


async def _delete_would(ctx: Context, share: Share, values: dict) -> api.Simulation:
    out = api.Simulation()
    _, file = _the_file(ctx, share, values)
    out.ok(f"{values['path']} ({_size(file.stat().st_size)}) is deleted from this OmniaCLI")
    if share.links:
        out.warn(f"It stays on {', '.join(share.links)}: a sync deletes nothing there, and does not bring it back")
    return out


async def _own_lock(ctx: Context, share: Share, values: dict) -> list[str]:
    return [Spaces.key(share.name)]


ACTIONS = (
    Action("sync", "Sync", None, _sync_would, role="developer", submit=_sync, params=_sync_params,
           applies=lambda ctx, share: bool(share.links),
           tooltip="New and updated files, with a linked OmniaCLI: nothing is deleted"),
    Action("copy", "Copy to a space", _copy, _copy_would, role="developer", params=_copy_params, locks=_copy_locks,
           outputs=(Port("files", api.FILES, "Files copied"),),
           applies=lambda ctx, share: len(_spaces(ctx).load().shares) > 1),
    Action("delete-file", "Delete a file", _delete, _delete_would, role="developer", locks=_own_lock,
           params=(Field("path", "File", required=True, help="One file, with its folders: out/setup.exe"),)),
)


class SpaceType(ListedType):
    name, label, plural, api_version = "space", "Space", "Spaces", api.OBJECT_API
    about = ("Folders of this OmniaCLI for the machines and the users you choose, synced with the linked OmniaCLIs. "
             "A new one is reached by the admins only.")
    needs = ("spaces",)
    editable = True

    def fields(self) -> list:
        return [
            Field("own_folder", "Its folder", kind="path", placeholder="empty: OmniaCLI makes one",
                  help="A folder of this computer that is there already; a space keeps the folder it was made with"),
            Field("letter", "Drive letter", kind="select", choices=LETTERS,
                  help="In a Windows machine, unless its row gives another"),
            Field("limit_gb", "Size limit (GB)", kind="number", placeholder="empty: none",
                  help="For the files OmniaCLI writes: a machine writes on the disk by itself, and is not stopped"),
            Field("linked", "Linked OmniaCLIs may sync with it", kind="checkbox",
                  help="Those listed below, and those whose own space of this name is synced with this OmniaCLI"),
            Table("machines", "Virtual machines", (
                Field("machine", "Machine", kind="select", required=True),
                Field("access", "Access", kind="select", choices=ACCESS),
                Field("letter", "Its letter there", kind="select", choices=(("", "as above"), *LETTERS[1:]))),
                "Those that see it, from their next start."),
            Table("users", "Users", (
                Field("user", "User", kind="select", required=True),
                Field("access", "Access", kind="select", choices=ACCESS)),
                "Besides the admins, who reach every space. To write, a user needs the developer role."),
            Table("syncs", "Synced with", (
                Field("link", "Linked OmniaCLI", kind="select", required=True),
                Field("direction", "Direction", kind="select", choices=WAYS)),
                "New and updated files only: nothing is ever deleted. The accesses stay on each side."),
        ]

    def choices(self, ctx: Context) -> dict:
        spaces = _spaces(ctx)
        return {"machines.machine": [(n, n) for n in sorted(spaces.machines())],
                "users.user": [(n, n) for n in sorted(spaces.settings.users) if spaces.settings.user_role(n)
                               in ("user", "developer")],
                "syncs.link": [(n, n) for n in sorted(spaces.settings.link_targets)]}

    def parse(self, name: str, data: dict) -> Share:
        def rows(key: str, column: str) -> dict[str, dict]:
            out = {}
            for row in data.get(key) or []:
                if not isinstance(row, dict) or not str(row.get(column) or ""):
                    raise ConfigError(f"{name}: a row of {key} names no {column}")
                if row[column] in out:
                    raise ConfigError(f"{name}: {row[column]} is given twice")
                out[row[column]] = row
            return out
        limit = str(data.get("limit_gb") or "").strip()
        if limit and not limit.isdigit():
            raise ConfigError(f"{name}: the size limit is a whole number of GB")
        syncs = rows("syncs", "link")
        return vmshares.parse_share(name, {
            "scope": "linked" if syncs or data.get("linked") else "local", "letter": data.get("letter") or "",
            "links": list(syncs), "directions": {n: r.get("direction") or BOTH for n, r in syncs.items()},
            "machines": {n: {"access": r.get("access") or READ, "letter": r.get("letter") or ""}
                         for n, r in rows("machines", "machine").items()},
            "users": {n: r.get("access") or READ for n, r in rows("users", "user").items()},
            "limit_gb": int(limit) if limit else None, "own_folder": data.get("own_folder") or ""})

    def to_dict(self, share: Share) -> dict:
        return {"own_folder": share.own_folder, "letter": share.letter, "limit_gb": share.limit_gb or "",
                "linked": share.scope == "linked",
                "machines": [{"machine": n, "access": m.access, "letter": m.letter}
                             for n, m in sorted((share.machines or {}).items())],
                "users": [{"user": n, "access": a} for n, a in sorted(share.users.items())],
                "syncs": [{"link": n, "direction": share.direction(n)} for n in share.links]}

    def listed(self, ctx: Context) -> dict[str, Listed]:
        spaces = _spaces(ctx)
        out = {}
        for name, share in spaces.load().shares.items():
            data = self.to_dict(share)
            if share.machines is None:
                # written before the accesses: the form starts from who sees it now
                data["machines"] = [{"machine": n, "access": m.access, "letter": ""}
                                    for n, m in spaces.seen_by(share).items()]
            out[name] = Listed(share, share.label, data=data)
        return out

    async def save(self, ctx: Context, original: str, share: Share, label: str) -> None:
        share.label = label
        await _spaces(ctx).save(original, share)

    async def delete(self, ctx: Context, name: str) -> None:
        await _spaces(ctx).delete(name)

    def delete_note(self, share: Share) -> str:
        return "Its folder and its files stay on this computer."

    def visible(self, ctx: Context, share: Share) -> bool:
        return bool(_spaces(ctx).right(ctx.caller, share))

    def pages(self, ctx: Context, share: Share) -> list[tuple[str, str]]:
        return [("Files", f"/vms/shares/{share.name}")]

    def summary(self, share: Share) -> str:
        who = f"{len(share.machines)} machines, {len(share.users)} users" if share.machines is not None \
            else "every machine, as before the accesses"
        return who + (f", synced with {', '.join(share.links)}" if share.links else "")

    def actions(self) -> list[Action]:
        return list(ACTIONS)

    async def describe(self, ctx: Context, share: Share) -> View:
        spaces = _spaces(ctx)
        root = spaces.load().path(share.name)
        used = await asyncio.to_thread(tree_size, root)
        view = View(facts=[("Folder", str(root)),
                           ("Holds", _size(used) + (f" of {share.limit_gb} GB" if share.limit_gb else "")),
                           ("In a machine", rf"\\vboxsvr\{vmshares.VBOX_PREFIX}{share.name}")])
        if share.machines is None:
            view.notes.append(("warn", "Written before the accesses: the machines see it as they did. "
                                       "Change it to choose who does"))
        seen = spaces.seen_by(share)
        if seen:
            view.tables.append(("Virtual machines", ["Machine", "Access", "Letter"], [
                [n, dict(ACCESS)[m.access], f"{m.letter}:" if m.letter else ""] for n, m in seen.items()]))
            view.notes.append(("ok", "A machine that is running gets a change at its next start"))
        if share.users:
            weak = {n for n, a in share.users.items()
                    if a == WRITE and spaces.settings.user_role(n) == "user"}
            view.tables.append(("Users", ["User", "Access"], [
                [n, dict(ACCESS)[a] + (" (reads: to write it needs the developer role)" if n in weak else "")]
                for n, a in sorted(share.users.items())]))
        state = spaces.state(share.name)
        rows = []
        for link in share.links:
            last = state.link(link).last
            rows.append([link, dict(WAYS)[share.direction(link)], last.get("when", "never"),
                         f"{last['sent']} sent, {last['received']} received, {len(last['conflicts'])} conflicts, "
                         f"{len(last['errors'])} not synced" if last else ""])
        for link, last in sorted(state.by().items()):
            rows.append([link, "by its own OmniaCLI", last["when"],
                         f"{last['sent']} sent from here, {last['received']} received"])
        if rows:
            view.tables.append(("Synced with", ["OmniaCLI", "Direction", "Last sync", "What it did"], rows))
        return view

    async def used_by(self, ctx: Context, share: Share) -> list[str]:
        return [f"build {n}: its files are in it" for n in _spaces(ctx).recipes(share.name)]
