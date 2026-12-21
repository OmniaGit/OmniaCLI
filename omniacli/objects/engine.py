# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The actions of the objects, the same way for every type: the parameters
checked, the role, the simulation, the run as a job with its locks, its log
and what it gives."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any

from ..fields import field_value
from ..jobs import SUCCESS, Job, JobFailed, JobManager
from . import registry, store
from .api import (ON_PART, OUTCOME, OUTCOME_KEY, Action, ActionRefused, ConfigError, Context, Found, ListedType,
                  ObjectType, Port, Simulation, View)

KIND = "object"  # of its jobs (jobs.KINDS)


class NotFound(Exception):
    pass


class Refused(Exception):
    """What was asked cannot be done now (the message says why)."""


class Forbidden(Exception):
    pass


class Engine:
    def __init__(self, folder: Path, jobs: JobManager, services: dict[str, Any], email_of):
        """folder: where the objects are kept; services: what the types may
        need, by name; email_of(user): the email of a user ("" none)."""
        self.folder, self.jobs, self.services, self.email_of = Path(folder), jobs, services, email_of
        self._saving = asyncio.Lock()
        self.services["objects"] = ObjectService(self)

    # --- types and objects --------------------------------------------------

    def types(self) -> dict[str, ObjectType]:
        return registry.registry().plugins

    def type(self, name: str) -> ObjectType:
        kind = self.types().get(name)
        if kind is None:
            raise NotFound(f"No type of object {name}: {registry.registry().why_missing(name)}")
        return kind

    def file(self, kind: ObjectType) -> Path:
        return self.folder / f"{kind.name}.yaml"

    def records(self, kind: ObjectType, user=None) -> dict[str, store.Record]:
        """{name: Record}; user: those it may know of."""
        if isinstance(kind, ListedType):
            found = {name: store.Record(name, one.workspace, one.label, one.value, one.data, one.error)
                     for name, one in kind.listed(self.context(kind)).items()}
        else:
            found = store.load(self.file(kind), kind)
        if user is None:
            return found
        ctx = self.context(kind, user)
        return {name: r for name, r in found.items()
                if (user.can("admin") if r.value is None else kind.visible(ctx, r.value))}

    @staticmethod
    def _kept_here(kind: ObjectType) -> None:
        if isinstance(kind, ListedType) and not kind.editable:
            raise Refused(f"A {kind.label.lower()} is made, changed and deleted on its own page"
                          + (f": {kind.page()}" if kind.page() else ""))

    def record(self, kind: ObjectType, name: str, user=None) -> store.Record:
        found = self.records(kind, user).get(name)
        if found is None:
            raise NotFound(f"No {kind.label.lower()} {name}")
        if found.error:
            raise Refused(f"{name} cannot be used: {found.error}")
        return found

    def context(self, kind: ObjectType, user=None, part: str = "") -> Context:
        folder = self.folder / "state" / kind.name
        # only a person signs: a token or a link has no email of its own
        name = user.name if user is not None and user.kind == "user" else ""
        return Context({n: self.services[n] for n in kind.needs}, folder, name,
                       self.email_of(name) if name else "", part, user)

    async def _others(self, kind: ObjectType, records: dict, name: str) -> dict:
        return {n: r.value for n, r in records.items() if n != name and not r.error}

    async def save(self, kind: ObjectType, original: str, name: str, data: dict) -> store.Record:
        """A new object, or one changed (original: its name before)."""
        self._kept_here(kind)
        async with self._saving:
            records = self.records(kind)
            if original and original not in records:
                raise NotFound(f"No {kind.label.lower()} {original}")
            if name != original and name in records:
                raise Refused(f"There is a {kind.label.lower()} {name} already")
            if original and self.jobs.is_busy(self.key(kind, original)):
                raise Refused(f"An action is running on {original}: change it when it ends")
            record = store.parse(kind, name, data)
            why = await kind.conflict(self.context(kind), record.value, await self._others(kind, records, original))
            if why:
                raise Refused(why)
            if isinstance(kind, ListedType):
                await kind.save(self.context(kind), original, record.value, record.label)
                return record
            records.pop(original, None)
            records[name] = record
            await asyncio.to_thread(store.save, self.file(kind), records)
            if original and original != name:
                await self._follow(kind.name, original, name)
            return record

    def _kept(self) -> list[tuple[ObjectType, dict[str, store.Record]]]:
        """The types whose objects are in this folder, with their objects; a
        file that cannot be read is said on its own page."""
        out = []
        for kind in self.types().values():
            if not isinstance(kind, ListedType):
                try:
                    out.append((kind, self.records(kind)))
                except ConfigError:
                    continue
        return out

    def users(self, type_name: str, name: str) -> list[str]:
        """The objects that name this one (ObjectType.uses), in words."""
        return [f"{kind.label.lower()} {r.name}" for kind, records in self._kept() for r in records.values()
                if not r.error and (type_name, name) in kind.uses(r.value)]

    async def _follow(self, type_name: str, old: str, new: str) -> None:
        for kind, records in self._kept():
            changed = False
            for r in records.values():
                if not r.error and (type_name, old) in kind.uses(r.value):
                    r.value = kind.follow(r.value, type_name, old, new)
                    r.data, changed = kind.to_dict(r.value), True
            if changed:
                await asyncio.to_thread(store.save, self.file(kind), records)

    async def renamed(self, type_name: str, old: str, new: str) -> None:
        """An object kept elsewhere has a new name: those that name it follow."""
        async with self._saving:
            await self._follow(type_name, old, new)

    async def delete(self, kind: ObjectType, name: str) -> None:
        self._kept_here(kind)
        async with self._saving:
            records = self.records(kind)
            record = records.get(name)
            if record is None:
                raise NotFound(f"No {kind.label.lower()} {name}")
            if self.jobs.is_busy(self.key(kind, name)):
                raise Refused(f"An action is running on {name}: delete it when it ends")
            users = [] if record.error else await self._used_by(kind, record)
            if users:
                raise Refused(f"{name} is in use, it is not deleted: {'; '.join(users)}")
            if isinstance(kind, ListedType):
                await kind.delete(self.context(kind), name)
                return
            del records[name]
            await asyncio.to_thread(store.save, self.file(kind), records)

    async def found(self, kind: ObjectType) -> tuple[list[Found], list[str]]:
        """What the type proposes, checked as a save would be."""
        present = await self._others(kind, self.records(kind), "")
        proposed, notes = await kind.found(self.context(kind), present)
        good = []
        for one in proposed:
            try:
                store.parse(kind, one.name, one.data)
                good.append(one)
            except ConfigError as exc:
                notes.append(str(exc))
        return good, notes

    async def save_found(self, kind: ObjectType, names: list[str]) -> list[str]:
        """The proposed objects of these names, found again now, saved."""
        proposed, _ = await self.found(kind)
        chosen = [f for f in proposed if f.name in names]
        gone = sorted(set(names) - {f.name for f in chosen})
        if gone:
            raise Refused(f"No longer proposed: {', '.join(gone)}; look at the list again")
        async with self._saving:
            records = self.records(kind)
            for one in chosen:
                if one.name in records:
                    raise Refused(f"There is a {kind.label.lower()} {one.name} already")
                record = store.parse(kind, one.name, one.data)
                why = await kind.conflict(self.context(kind), record.value, await self._others(kind, records, ""))
                if why:
                    raise Refused(why)
                records[one.name] = record
            await asyncio.to_thread(store.save, self.file(kind), records)
        return [f.name for f in chosen]

    def builders(self) -> set[str]:
        """Where the objects build, on this OmniaCLI (ObjectType.builds_on)."""
        out = set()
        for kind in self.types().values():
            if isinstance(kind, ListedType):
                continue
            ctx = self.context(kind)
            try:
                found = self.records(kind).values()
            except ConfigError:
                continue
            for record in found:
                if record.value is None:
                    continue
                try:
                    out |= {r.vm for r in kind.builds_on(ctx, record.value) if not r.link}
                except ConfigError:
                    continue
        return out

    async def view(self, kind: ObjectType, record: store.Record) -> tuple[View, list[str]]:
        ctx = self.context(kind)
        view, users = await asyncio.gather(kind.describe(ctx, record.value), self._used_by(kind, record))
        return view, users

    async def _used_by(self, kind: ObjectType, record: store.Record) -> list[str]:
        """Who uses it: what its type knows, and the objects that name it."""
        known = await kind.used_by(self.context(kind), record.value)
        return list(dict.fromkeys([*known, *self.users(kind.name, record.name)]))

    # --- actions -------------------------------------------------------------

    @staticmethod
    def key(kind: ObjectType, name: str) -> str:
        """What a job on the object holds."""
        return f"object/{kind.name}/{name}"

    def actions(self, kind: ObjectType, record: store.Record, on: str, user=None, part: str = "") -> list[Action]:
        """What the object, or a part of it, can be asked."""
        ctx = self.context(kind, user, part)
        return [a for a in [*kind.actions(), *kind.own_actions(ctx, record.value)]
                if a.on == on and (a.applies is None or a.applies(ctx, record.value))]

    def action(self, kind: ObjectType, record: store.Record, action_id: str, part: str = "") -> Action:
        ctx = self.context(kind, None, part)
        found = next((a for a in [*kind.actions(), *kind.own_actions(ctx, record.value)] if a.id == action_id), None)
        if found is None:
            raise NotFound(f"A {kind.label.lower()} has no action {action_id}")
        if (found.on == ON_PART) != bool(part):
            raise Refused(f"{found.label} is for a part of the {kind.label.lower()}" if found.on == ON_PART
                          else f"{found.label} is for the whole {kind.label.lower()}")
        if found.applies is not None and not found.applies(ctx, record.value):
            raise NotFound(f"{record.name} has no action {action_id}" + (f" on {part}" if part else ""))
        return found

    async def params(self, kind: ObjectType, record: store.Record, action: Action, user, part: str = "") -> list:
        """The fields the action asks, for this object now."""
        fields = action.params
        if callable(fields):
            fields = fields(self.context(kind, user, part), record.value)
            if inspect.isawaitable(fields):
                fields = await fields
        return list(fields)

    async def _ready(self, kind: ObjectType, record: store.Record, action: Action, user, part: str,
                     raw: dict) -> tuple[Context, dict]:
        """The context and the checked values of an action the user may run."""
        if not user.can(action.role):
            raise Forbidden(f"The {action.role} role is required")
        ctx = self.context(kind, user, part)
        values = {f.key: field_value(f, raw.get(f.key))
                  for f in await self.params(kind, record, action, user, part)}
        if action.role_for is not None:
            role = await action.role_for(ctx, record.value, values)
            if not user.can(role):
                raise Forbidden(f"The {role} role is required for this")
        if action.signed and not ctx.email:
            raise Refused(f"{action.label} is signed by who runs it: "
                          + (f"{ctx.user} has no email, set it on the Users page" if ctx.user else
                             "a user who logs in here runs it"))
        return ctx, values

    async def simulate(self, kind: ObjectType, record: store.Record, action: Action, user, part: str = "",
                       raw: dict | None = None) -> Simulation:
        """What the action would do now; nothing is changed. Why it cannot
        run is a line of it."""
        ctx, values = await self._ready(kind, record, action, user, part, raw or {})
        try:
            return await action.simulate(ctx, record.value, values)
        except (JobFailed, ActionRefused) as exc:
            out = Simulation()
            out.stop(str(exc))
            return out

    async def start(self, kind: ObjectType, record: store.Record, action: Action, user, part: str = "",
                    raw: dict | None = None, source: str = "") -> Job:
        """The action as a job: job.result has the object, the action and
        the outputs."""
        ctx, values = await self._ready(kind, record, action, user, part, raw or {})
        source = source or f"manual: {user}"

        def wrap(what):
            """what(job) with the object and what it gives in the job's result."""
            async def run(job: Job) -> None:
                job.result = {"object": {"type": kind.name, "name": record.name, "action": action.id,
                                         **({"part": part} if part else {})}, "outputs": {}}
                given = await what(job) or {}
                missing = [p.key for p in action.outputs if p.key not in given]
                if missing:
                    raise JobFailed(f"{action.label} gave no {', '.join(missing)}")
                job.result["outputs"] = {**{p.key: given[p.key] for p in action.outputs}, OUTCOME_KEY: SUCCESS}
                for port in action.outputs:
                    job.log(f"--- {port.label or port.key}: {given[port.key]}")
            return run

        if action.submit is not None:
            return await action.submit(ctx, record.value, values, source, wrap)
        keys = [self.key(kind, record.name)] if action.alone else []
        if action.locks is not None:
            keys += await action.locks(ctx, record.value, values)
        return self.jobs.submit(f"{record.name}: {action.label}", list(dict.fromkeys(keys)), source,
                                wrap(lambda job: action.run(ctx, job, record.value, values)), kind=KIND)

    @staticmethod
    def outputs(action: Action) -> list[Port]:
        """What the action gives: its own outputs, and how it ended."""
        return [*action.outputs, Port(OUTCOME_KEY, OUTCOME, "How it ended")]


class ObjectService:
    """The other objects, for a type whose actions run theirs (needs
    "objects"): with the caller's own role, each as its own job. What cannot
    be asked is an ActionRefused."""

    def __init__(self, engine: Engine):
        self.engine, self.jobs = engine, engine.jobs

    def _find(self, type_name: str, name: str, action: str, user):
        try:
            kind = self.engine.type(type_name)
            record = self.engine.record(kind, name, user)
            return kind, record, self.engine.action(kind, record, action)
        except (NotFound, Refused, ConfigError) as exc:
            raise ActionRefused(str(exc)) from None

    def names(self, type_name: str, user=None) -> dict[str, str]:
        """{name: label} of a type; none when they cannot be read."""
        try:
            return {r.name: r.label for r in self.engine.records(self.engine.type(type_name), user).values()}
        except (NotFound, ConfigError):
            return {}

    def value(self, type_name: str, name: str) -> Any:
        """An object as its type made it; None when it is not there or cannot be used."""
        try:
            return self.engine.record(self.engine.type(type_name), name).value
        except (NotFound, Refused, ConfigError):
            return None

    async def params(self, type_name: str, name: str, action: str, user) -> list:
        kind, record, asked = self._find(type_name, name, action, user)
        return await self.engine.params(kind, record, asked, user)

    async def simulate(self, type_name: str, name: str, action: str, user, values: dict) -> Simulation:
        kind, record, asked = self._find(type_name, name, action, user)
        return await self._told(self.engine.simulate(kind, record, asked, user, "", values))

    async def start(self, type_name: str, name: str, action: str, user, values: dict, source: str) -> Job:
        kind, record, asked = self._find(type_name, name, action, user)
        return await self._told(self.engine.start(kind, record, asked, user, "", values, source))

    @staticmethod
    async def _told(call):
        try:
            return await call
        except (Refused, Forbidden, ConfigError) as exc:
            raise ActionRefused(str(exc)) from None
