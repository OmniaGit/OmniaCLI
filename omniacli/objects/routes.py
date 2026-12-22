# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The pages and the API of the objects, the same for every type."""

from __future__ import annotations

import dataclasses
import inspect

from fastapi import Body, Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

from ..spaceops import SpaceRefused
from .api import ON_OBJECT, ON_PART, ActionRefused, ConfigError, JobFailed, ListedType, Table
from .engine import Engine, Forbidden, NotFound, Refused


def _dialogs(engine: Engine, kind, record, user, part: str = "") -> list[dict]:
    """The buttons of the actions the caller may run, on the object or on a part."""
    if user.kind == "token":
        return []
    return [{"id": a.id, "label": a.label, "tooltip": a.tooltip}
            for a in engine.actions(kind, record, ON_PART if part else ON_OBJECT, user, part)
            if a.button and user.can(a.role)]


def _form(kind, known: dict | None = None) -> list[dict]:
    """The fields of a type for the form's script; known: the choices there are now."""
    known = known or {}

    def one(f, where: str = "") -> dict:
        return {"key": f.key, "label": f.label, "kind": f.kind, "required": f.required,
                "placeholder": f.placeholder, "help": f.help, "default": f.default, "shown_with": f.shown_with,
                "buttons": [{"label": b.label, "id": b.route} for b in f.buttons],
                "choices": [list(c) for c in known.get(where + f.key, f.choices)]}
    return [{"key": f.key, "label": f.label, "help": f.help, "columns": [one(c, f"{f.key}.") for c in f.columns]}
            if isinstance(f, Table) else one(f) for f in kind.fields()]


def install(app: FastAPI, engine: Engine, templates, anyone, admin) -> None:
    """anyone, admin: the dependencies that give the caller, refused below that role."""

    async def told(call):
        """What call gives; what it refuses, as the interface expects it."""
        try:
            return await call
        except NotFound as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
        except Forbidden as exc:
            raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from None
        except (Refused, ActionRefused, ConfigError, JobFailed, SpaceRefused) as exc:
            return JSONResponse({"error": str(exc)}, status_code=status.HTTP_400_BAD_REQUEST)
        except OSError as exc:
            return JSONResponse({"error": f"{exc.strerror}: {exc.filename}"}, status_code=500)

    def type_of(name: str):
        try:
            return engine.type(name)
        except NotFound as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None

    def record_of(kind, name: str, me):
        try:
            return engine.record(kind, name, me)
        except NotFound as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
        except (Refused, ConfigError) as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None

    def form_data(record) -> dict:
        return {"label": record.label, **record.data}

    @app.get("/objects/{type}")
    async def objects_page(request: Request, type: str, found: bool = False, me=Depends(anyone)):
        """The objects of a type; found: with those OmniaCLI proposes."""
        kind = type_of(type)
        error, records = "", {}
        try:
            records = engine.records(kind, me)
        except ConfigError as exc:
            error = str(exc)
        rows = [{"name": r.name, "label": r.label, "error": r.error,
                 "summary": "" if r.error else kind.summary(r.value),
                 "text": config_text(r)} for r in sorted(records.values(), key=lambda r: r.name.lower())]
        proposed, notes = [], []
        if found and me.can("admin") and kind.offers_found and not error:
            try:
                proposed, notes = await engine.found(kind)
            except (ConfigError, JobFailed) as exc:
                error = str(exc)
        return templates.TemplateResponse(request, "objects.html", {
            "kind": kind, "rows": rows, "error": error,
            "form": await form_of(kind, me), "own": kept_here(kind),
            "file": "" if isinstance(kind, ListedType) else engine.file(kind), "page": page_of(kind),
            "looked": found, "proposed": [dataclasses.asdict(f) for f in proposed], "not_proposed": notes})

    def page_of(kind, name: str = "") -> str:
        """Where a listed type's objects are changed; "" for those kept here."""
        return kind.page(name) if isinstance(kind, ListedType) else ""

    def kept_here(kind) -> bool:
        """Whether its objects are made and changed with the form."""
        return not isinstance(kind, ListedType) or kind.editable or bool(kind.form_template)

    async def form_of(kind, me) -> list[dict] | dict:
        """The form, for who may use it; a dialog of the type's own: what it is drawn with."""
        if not me.can("admin"):
            return []
        known = kind.choices(engine.context(kind, me))
        known = await known if inspect.isawaitable(known) else known
        return known if kind.form_template else _form(kind, known)

    async def data_of(kind, record, me) -> dict:
        """The object as its form shows it, for who may change it."""
        if not me.can("admin"):
            return {}
        if kind.form_template:
            return await kind.form_data(engine.context(kind, me), record.value)
        return form_data(record)

    def config_text(record) -> str:
        return " ".join(str(x) for x in (record.name, record.label, record.data))

    async def design_page(request: Request, kind, name: str, me):
        if not kind.design_template:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"A {kind.label.lower()} is not drawn")
        record = record_of(kind, name, me) if name else None
        return templates.TemplateResponse(request, kind.design_template, {
            "kind": kind, "name": name, "data": form_data(record) if record else {},
            "form": _form(kind, await choices_of(kind, me)), "choices": await choices_of(kind, me)})

    async def choices_of(kind, me) -> dict:
        known = kind.choices(engine.context(kind, me))
        return await known if inspect.isawaitable(known) else known

    @app.get("/design/{type}")
    async def design_new(request: Request, type: str, me=Depends(admin)):
        """A new object of a type drawn (ObjectType.design_template)."""
        return await design_page(request, type_of(type), "", me)

    @app.get("/design/{type}/{name}")
    async def design_one(request: Request, type: str, name: str, me=Depends(admin)):
        """An object of a type drawn, to change it."""
        return await design_page(request, type_of(type), name, me)

    @app.get("/api/objects/{type}/choices")
    async def object_choices(type: str, me=Depends(admin)):
        """What its form and its designer offer now (a list refreshed)."""
        return await choices_of(type_of(type), me)

    @app.get("/objects/{type}/{name}")
    async def object_page(request: Request, type: str, name: str, me=Depends(anyone)):
        kind = type_of(type)
        record = record_of(kind, name, me)
        try:
            view, users = await engine.view(kind, record)
        except (ConfigError, JobFailed) as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
        running = [j for j in engine.jobs.jobs.values() if not j.finished_flag
                   and (j.result or {}).get("object", {}).get("name") == name
                   and (j.result or {}).get("object", {}).get("type") == type]
        return templates.TemplateResponse(request, "object.html", {
            "kind": kind, "record": record, "view": view, "users": users, "running": running,
            "form": await form_of(kind, me),
            "data": await data_of(kind, record, me),
            "pages": kind.pages(engine.context(kind, me), record.value),
            "delete_note": kind.delete_note(record.value), "own_buttons": _dialogs(engine, kind, record, me),
            "page": page_of(kind, name) if isinstance(kind, ListedType) and me.can(kind.page_role) else "",
            "own": kept_here(kind),
            "part_buttons": {p.key: _dialogs(engine, kind, record, me, p.key) for p in view.parts}})

    @app.get("/objects/{type}/{name}/{action}/fields")
    async def object_action_fields(request: Request, type: str, name: str, action: str, part: str = "",
                                   me=Depends(anyone)):
        """The fields of an action's dialog, drawn."""
        kind = type_of(type)
        record = record_of(kind, name, me)

        async def fields():
            asked = engine.action(kind, record, action, part)
            if not me.can(asked.role):
                raise Forbidden(f"The {asked.role} role is required")
            return templates.TemplateResponse(request, "_object_fields.html", {
                "fields": await engine.params(kind, record, asked, me, part), "action": asked})
        return await told(fields())

    # --- the API -------------------------------------------------------------

    @app.get("/api/objects")
    async def objects_types(me=Depends(anyone)):
        """The types, with their fields and actions: what each takes and gives."""
        return {"types": [{"name": kind.name, "label": kind.label, "plural": kind.plural, "fields": _form(kind),
                           "actions": [{"id": a.id, "label": a.label, "role": a.role, "on": a.on,
                                        "inputs": [dataclasses.asdict(p) for p in a.inputs],
                                        "outputs": [dataclasses.asdict(p) for p in engine.outputs(a)]}
                                       for a in kind.actions()]} for kind in engine.types().values()]}

    @app.get("/api/objects/{type}")
    async def objects_list(type: str, me=Depends(anyone)):
        kind = type_of(type)

        async def rows():
            return {"objects": [{"name": r.name, "workspace": r.workspace, "error": r.error, **form_data(r)}
                                for r in engine.records(kind, me).values() if isinstance(r.data, dict)]}
        return await told(rows())

    @app.post("/api/objects/{type}/save")
    async def object_save(type: str, payload: dict = Body(...), me=Depends(admin)):
        """A new object, or one changed: {original, name, data}."""
        kind = type_of(type)

        async def save():
            data = payload.get("data")
            record = await engine.save(kind, str(payload.get("original") or ""),
                                       str(payload.get("name") or "").strip(), data if isinstance(data, dict) else {})
            return {"ok": True, "name": record.name}
        return await told(save())

    @app.post("/api/objects/{type}/found")
    async def objects_found_save(type: str, payload: dict = Body(...), me=Depends(admin)):
        """The proposed objects an admin confirmed: {names}."""
        kind = type_of(type)
        names = payload.get("names")

        async def save():
            if not isinstance(names, list) or not names:
                raise Refused("Choose at least one")
            return {"ok": True, "saved": await engine.save_found(kind, [str(n) for n in names])}
        return await told(save())

    @app.post("/api/objects/{type}/{name}/delete")
    async def object_delete(type: str, name: str, me=Depends(admin)):
        kind = type_of(type)

        async def delete():
            await engine.delete(kind, name)
            return {"ok": True}
        return await told(delete())

    @app.post("/api/objects/{type}/form/{button}")
    async def object_form_button(type: str, button: str, payload: dict = Body(...), me=Depends(admin)):
        """A button of the form: {data}, what is typed in it; nothing is saved."""
        kind = type_of(type)
        data = payload.get("data")

        async def ask():
            if button not in {b.route for f in kind.fields() if not isinstance(f, Table) for b in f.buttons}:
                raise NotFound(f"The form of a {kind.label.lower()} has no button {button}")
            return await kind.form_button(engine.context(kind, me), button, data if isinstance(data, dict) else {})
        return await told(ask())

    def values_of(payload: dict) -> tuple[str, dict]:
        values = payload.get("values")
        return str(payload.get("part") or ""), values if isinstance(values, dict) else {}

    @app.post("/api/objects/{type}/{name}/{action}/simulate")
    async def object_simulate(type: str, name: str, action: str, payload: dict = Body(default={}), me=Depends(anyone)):
        """What the action would do now: {part, values}; nothing is changed."""
        kind = type_of(type)
        part, values = values_of(payload)

        async def simulate():
            record = record_of(kind, name, me)
            done = await engine.simulate(kind, record, engine.action(kind, record, action, part), me, part, values)
            return {"possible": done.possible, "lines": [{"level": lv, "text": t} for lv, t in done.lines],
                    "outputs": done.outputs}
        return await told(simulate())

    @app.post("/api/objects/{type}/{name}/{action}/run")
    async def object_run(type: str, name: str, action: str, payload: dict = Body(default={}), me=Depends(anyone)):
        """The action as a job: {part, values}."""
        kind = type_of(type)
        part, values = values_of(payload)

        async def run():
            if me.kind == "token":
                raise Forbidden("A token only reads")
            record = record_of(kind, name, me)
            job = await engine.start(kind, record, engine.action(kind, record, action, part), me, part, values)
            return {"job": job.id}
        return await told(run())
