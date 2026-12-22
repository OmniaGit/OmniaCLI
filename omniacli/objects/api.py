# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The contract between OmniaCLI and a type of object.

A type is a Python class, ObjectType, named by an entry point of the group
"omniacli.objects" of an installed package:

    [project.entry-points."omniacli.objects"]
    telegram = "omniacli_telegram:Telegram"

It imports from OmniaCLI only this module. It says:

- its data: fields (plugin_api.Field) and tables of them, checked by parse;
- its actions, each with what it takes (inputs) and gives (outputs), so that
  the output of one can be the input of the next; an input may be missing,
  an output never is: at least how it ended (OUTCOME);
- how each action is simulated: what it would do, changing nothing;
- what an object shows on its page (describe), its parts included (a
  repository's working copies), which may have actions of their own;
- who uses an object (used_by): one in use is not deleted.

OmniaCLI does the rest, the same for every type: the pages, the search, the
form, the file, the roles, the workspace, the jobs with their log and Stop,
the locks.
"""

from __future__ import annotations

import inspect
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Union

from ..auth import ROLES as ACCESS_ROLES
from ..config import ConfigError
from ..jobs import Job, JobFailed
from ..plugin_api import FIELD_KINDS, ActionRefused, Field, FormButton

__all__ = ["OBJECT_API", "Action", "ActionRefused", "ConfigError", "Context", "Field", "FormButton", "Found",
           "Job", "JobFailed", "Listed", "ListedType", "ObjectType", "Part", "Port", "Simulation", "Table", "View"]

# the version of this contract: a type declares the one it was written for
OBJECT_API = 1
ENTRY_POINT_GROUP = "omniacli.objects"

# what an input or an output is: two are joined only when of the same kind
COMMIT, FILES, VERSION, REPORT, TEXT, OUTCOME = PORT_KINDS = (
    "commit", "files", "version", "report", "text", "outcome")
# the output every action gives, added by OmniaCLI
OUTCOME_KEY = "outcome"

ON_OBJECT, ON_PART = "object", "part"
_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")
# of a type's fields, besides those of the plugins: password, written and never
# shown (to_dict leaves it out); lines, a text of more lines. Such a field may
# have shown_with "<field>=<value>" or "<field>!=<value>", and buttons that
# ask the type (form_button; route: its id)
FORM_KINDS = (*FIELD_KINDS, "password", "lines")
# keys of an object's data that are OmniaCLI's own
CORE_KEYS = ("name", "label", "workspace")


@dataclass
class Port:
    """An input or an output of an action. An input's key is one of the
    action's params: the value a block before it gives fills that param."""

    key: str
    kind: str
    label: str = ""


@dataclass
class Table:
    """A field of an object that is a list of rows, each with these columns."""

    key: str
    label: str
    columns: tuple
    help: str = ""
    # its rows are blocks, drawn above it and joined with the mouse
    # (OmniaFlowChart.editor): {"name": the column of a block's name, "after":
    # the column of those it comes after ("a, b if failed, c always"),
    # "what": the columns that say what it does}; empty: a table only
    drawn: dict = field(default_factory=dict)


@dataclass
class Simulation:
    """What an action would do: lines (level, text), and the outputs it
    would give when they are known before.
    ok: as it will go; warn: it runs, and there is something to know; stop:
    it would fail, it is not run; later: known only by running it."""

    lines: list[tuple[str, str]] = field(default_factory=list)
    outputs: dict = field(default_factory=dict)

    def ok(self, text: str) -> None:
        self.lines.append(("ok", text))

    def warn(self, text: str) -> None:
        self.lines.append(("warn", text))

    def stop(self, text: str) -> None:
        self.lines.append(("stop", text))

    def later(self, text: str) -> None:
        self.lines.append(("later", text))

    @property
    def possible(self) -> bool:
        return all(level != "stop" for level, _ in self.lines)


@dataclass
class Part:
    """Something of an object with actions of its own: key names it, unique
    in the object."""

    key: str
    title: str
    # (label, value), as an object's facts
    facts: list[tuple[str, str]] = field(default_factory=list)
    # (level, text), as a simulation's
    notes: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class View:
    """What the page of an object shows, besides its actions."""

    facts: list[tuple[str, str]] = field(default_factory=list)
    # (title, [column], [[cell]])
    tables: list[tuple[str, list[str], list[list[str]]]] = field(default_factory=list)
    # the heading over the parts, and the parts
    parts_title: str = ""
    parts: list[Part] = field(default_factory=list)
    notes: list[tuple[str, str]] = field(default_factory=list)
    # a drawing of blocks (_flow_chart.html): {name, columns, blocks, links}
    chart: dict = field(default_factory=dict)


@dataclass
class Found:
    """An object OmniaCLI proposes from what it already knows: nothing is
    saved until an admin confirms it."""

    name: str
    data: dict
    notes: list[str] = field(default_factory=list)


@dataclass
class Listed:
    """An object kept elsewhere (ListedType)."""

    value: Any
    label: str = ""
    workspace: str = "main"
    # why its actions cannot be used now
    error: str = ""
    # an editable type's: the object as its form shows it
    data: dict = field(default_factory=dict)


@dataclass
class Context:
    """What an action, a simulation or a page works with."""

    # the services the type needs, by name (services.py)
    services: dict[str, Any]
    # a folder of the type's own for what it must remember
    folder: Path
    # who asks: the name, and the email of the Users page ("" none)
    user: str = ""
    email: str = ""
    part: str = ""
    # who asks, whoever it is (auth.Principal: a user, a link, a token);
    # None when OmniaCLI looks by itself
    caller: Any = None

    @property
    def author(self) -> tuple[str, str]:
        """(name, email) of who signs what the action makes (Action.signed)."""
        return self.user, self.email


@dataclass
class Action:
    """run(ctx, job, obj, values) -> dict: its outputs, by key; a failure is
    JobFailed. simulate(ctx, obj, values) -> Simulation: changes nothing.
    values: its params, checked; ctx.part: the part it acts on (on=ON_PART).

    submit(ctx, obj, values, source, wrap) -> Job (async), in place of run:
    the action starts its own job, with its title and its locks, running
    wrap(what) where what(job) is what run would do. ActionRefused when it
    cannot be asked now."""

    id: str
    label: str
    run: Callable | None
    simulate: Callable
    # the lowest role that may run it; role_for(ctx, obj, values) -> role
    # (async) may ask for a higher one, for what it is asked to do
    role: str = "admin"
    role_for: Callable | None = None
    on: str = ON_OBJECT
    # Fields, or params(ctx, obj) -> Fields (async): when they depend on the object
    params: Union[tuple, Callable] = ()
    inputs: tuple = ()
    outputs: tuple = ()
    # what it holds while it runs, over the object itself: locks(ctx, obj,
    # values) -> [key]; an action holding none of the object (alone=False)
    # may run beside another
    locks: Callable | None = None
    alone: bool = True
    submit: Callable | None = None
    # applies(ctx, obj) -> bool: whether this object, or ctx.part of it, has
    # the action; None: always
    applies: Callable | None = None
    # it makes something with an author: who runs it is a user with an email
    signed: bool = False
    # False: a flow's only, no button on the page
    button: bool = True
    icon: str = ""
    tooltip: str = ""


class ObjectType(ABC):
    name: str = ""
    label: str = ""
    plural: str = ""
    api_version: int = 0
    # a line under the title of its page
    about: str = ""
    # the names of the services it works with (services.py)
    needs: tuple = ()
    # where the load of its objects is read, by their names (_load.html,
    # OmniaLoad.byName): their rows and pages show it; "" none
    load_url: str = ""
    # a dialog of its own that makes, changes and deletes its objects, in
    # place of the form of its fields: a template defining omniaObjectForm
    # with open(name, data) and remove(name) -> {error}; choices(ctx) is what
    # it is drawn with, form_data(ctx, obj) the object as it shows it
    form_template: str = ""

    @abstractmethod
    def fields(self) -> list:
        """Its data: Field and Table."""

    @abstractmethod
    def parse(self, name: str, data: dict) -> Any:
        """The object of these data; ConfigError when they cannot be used."""

    @abstractmethod
    def to_dict(self, obj: Any) -> dict:
        """Its data, as they are kept and as the form shows them."""

    def summary(self, obj: Any) -> str:
        """A line of the list."""
        return ""

    async def describe(self, ctx: Context, obj: Any) -> View:
        return View()

    def actions(self) -> list[Action]:
        """The actions every object of the type has."""
        return []

    def own_actions(self, ctx: Context, obj: Any) -> list[Action]:
        """More actions, of this object only (those its own plugin gives)."""
        return []

    def visible(self, ctx: Context, obj: Any) -> bool:
        """Whether ctx.caller may know of it; one it may not is told as one
        that is not there."""
        return True

    def choices(self, ctx: Context) -> dict[str, list]:
        """The choices of its form known only now: {field, or table.column:
        [(value, label)]}; it may be async."""
        return {}

    async def form_data(self, ctx: Context, obj: Any) -> dict:
        """The object as the dialog of form_template shows it."""
        return {}

    async def form_button(self, ctx: Context, button: str, data: dict) -> dict:
        """A button of a field of the form, with what is typed in it now:
        {"fill": {field: value}, "notes": [text]}; it saves nothing."""
        raise ConfigError(f"no button {button}")

    def pages(self, ctx: Context, obj: Any) -> list[tuple[str, str]]:
        """More pages of the object: (label, path)."""
        return []

    def delete_note(self, obj: Any) -> str:
        """What is told before it is deleted."""
        return ""

    async def used_by(self, ctx: Context, obj: Any) -> list[str]:
        """Who uses it, in words; one in use is not deleted."""
        return []

    def uses(self, obj: Any) -> list[tuple[str, str]]:
        """The other objects it names: (type, name). Each tells it in its
        "Used in", and is not deleted before."""
        return []

    def builds_on(self, ctx: "Context", obj: Any) -> list:
        """Where it builds (virtualmachines.MachineRef): they see the folder
        of the builds."""
        return []

    def follow(self, obj: Any, type: str, old: str, new: str) -> Any:
        """obj naming new where it named old, an object of type renamed (one of uses)."""
        return obj

    async def conflict(self, ctx: Context, obj: Any, others: dict[str, Any]) -> str:
        """Why obj cannot stand beside the others ({name: object}); "": it can."""
        return ""

    async def found(self, ctx: Context, present: dict[str, Any]) -> tuple[list[Found], list[str]]:
        """The objects to propose (not among present), and what could not be
        proposed and why (offers_found)."""
        return [], []

    @property
    def offers_found(self) -> bool:
        return type(self).found is not ObjectType.found

    def self_test(self) -> list[str]:
        """What keeps it from working here; empty when nothing does."""
        return []


class ListedType(ObjectType):
    """A type whose objects are kept elsewhere: listed reads them where they
    are, and they are made, changed and deleted there (page), not here;
    unless it is editable: then save and delete do it where they are kept,
    and it has fields, parse and to_dict as any type."""

    # who may open page(name)
    page_role: str = "admin"
    # the button of its list that opens page()
    page_label: str = "Add, change or remove one"
    editable: bool = False

    async def save(self, ctx: Context, original: str, obj: Any, label: str) -> None:
        """An editable type: obj new, or in the place of original."""
        raise NotImplementedError

    async def delete(self, ctx: Context, name: str) -> None:
        raise NotImplementedError

    def fields(self) -> list:
        return []

    def parse(self, name: str, data: dict) -> Any:
        raise ConfigError(f"{name}: a {self.label.lower()} is made on its own page")

    def to_dict(self, obj: Any) -> dict:
        return {}

    @abstractmethod
    def listed(self, ctx: Context) -> dict[str, Listed]:
        """{name: Listed}; ConfigError when they cannot be read."""

    def page(self, name: str = "") -> str:
        """The path of the page where it is changed; no name: of all of them."""
        return ""


_ASYNC = ("describe", "used_by", "conflict", "found", "form_button", "form_data")
_ASYNC_LISTED = ("save", "delete")


def contract_problems(cls) -> list[str]:
    """What keeps cls from being a type of this contract; empty when it is one."""
    if not (inspect.isclass(cls) and issubclass(cls, ObjectType)):
        return [f"{cls!r} is not a subclass of omniacli.objects.api.ObjectType"]
    problems = []
    missing = sorted(getattr(cls, "__abstractmethods__", ()))
    if missing:
        problems.append(f"does not implement {', '.join(missing)}")
    if cls.api_version != OBJECT_API:
        problems.append(f"written for object API {cls.api_version!r}, this OmniaCLI has {OBJECT_API}")
    waited = (*_ASYNC, *_ASYNC_LISTED) if issubclass(cls, ListedType) else _ASYNC
    problems += [f"{m} must be async def" for m in waited if not inspect.iscoroutinefunction(getattr(cls, m))]
    return problems


def _field_problems(fields, where: str) -> list[str]:
    problems, keys = [], set()
    for f in fields:
        if not isinstance(f, Field):
            problems.append(f"{where}: {f!r} is not a Field")
            continue
        if f.kind not in FIELD_KINDS:
            problems.append(f"{where}: field {f.key}: kind {f.kind!r} is not one of {', '.join(FIELD_KINDS)}")
        if f.key in keys:
            problems.append(f"{where}: field {f.key} given twice")
        keys.add(f.key)
    return problems


def parts_problems(kind: ObjectType) -> list[str]:
    """What is wrong in the fields and actions of a type made from a class
    that passed contract_problems."""
    problems, keys = [], set()
    for f in kind.fields():
        if isinstance(f, Table):
            problems += _field_problems(f.columns, f"table {f.key}")
        elif not isinstance(f, Field):
            problems.append(f"{f!r} is not a Field nor a Table")
            continue
        elif f.kind not in FORM_KINDS:
            problems.append(f"field {f.key}: kind {f.kind!r} is not one of {', '.join(FORM_KINDS)}")
        if f.key in CORE_KEYS:
            problems.append(f"field {f.key} is a key of OmniaCLI")
        if f.key in keys:
            problems.append(f"field {f.key} given twice")
        keys.add(f.key)
    ids = set()
    for a in kind.actions():
        if not isinstance(a, Action):
            problems.append(f"{a!r} is not an Action")
            continue
        where = f"action {a.id}"
        if not _ID.fullmatch(a.id) or a.id in ids:
            problems.append(f"action id {a.id!r} is not unique lower case letters, digits, _ and -")
        ids.add(a.id)
        if (a.run is None) == (a.submit is None):
            problems.append(f"{where}: it has one of run and submit")
        for what in ("run", "simulate", "submit"):
            given = getattr(a, what)
            if (given is not None or what == "simulate") and not inspect.iscoroutinefunction(given):
                problems.append(f"{where}: {what} must be async def")
        if a.role not in ACCESS_ROLES:
            problems.append(f"{where}: role {a.role!r} is not one of {', '.join(ACCESS_ROLES)}")
        if a.on not in (ON_OBJECT, ON_PART):
            problems.append(f"{where}: on must be {ON_OBJECT} or {ON_PART}")
        for port in (*a.inputs, *a.outputs):
            if not isinstance(port, Port) or port.kind not in PORT_KINDS:
                problems.append(f"{where}: {port!r} is not a Port of kind {', '.join(PORT_KINDS)}")
        if any(p.key == OUTCOME_KEY for p in a.outputs if isinstance(p, Port)):
            problems.append(f"{where}: the output {OUTCOME_KEY} is OmniaCLI's")
        if not callable(a.params):
            problems += _field_problems(a.params, where)
            known = {f.key for f in a.params if isinstance(f, Field)}
            problems += [f"{where}: the input {p.key} is not one of its params" for p in a.inputs
                         if isinstance(p, Port) and p.key not in known]
    return problems
