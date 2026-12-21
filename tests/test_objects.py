# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The common structure of the objects (omniacli/objects): the contract, an
add-in from outside, the file, the engine; no type named by any of them."""
import ast
import re
import asyncio
from pathlib import Path

import pytest

import omniacli.objects as objects_package
from omniacli.jobs import JobManager
from omniacli.auth import Principal
from omniacli.objects import api, registry, store
from omniacli.objects.engine import Engine, Forbidden, NotFound, Refused

from .test_app import AUTH, HOST, client, wait_job  # noqa: F401 - client is a fixture
from .test_plugins import FakeEntryPoint

ADMIN, DEV, VIEWER = Principal("ann", "admin"), Principal("dan", "developer"), Principal("vic", "user")


class Bell(api.ObjectType):
    """An add-in as an outside package writes it: only api.py imported."""

    name, label, plural, api_version = "bell", "Bell", "Bells", api.OBJECT_API

    def fields(self):
        return [api.Field("tone", "Tone", required=True), api.Table("times", "Times", (api.Field("at", "At"),))]

    def parse(self, name, data):
        if not data.get("tone"):
            raise api.ConfigError(f"{name}: no tone")
        return {"tone": data["tone"], "times": data.get("times") or []}

    def to_dict(self, obj):
        return dict(obj)

    async def used_by(self, ctx, obj):
        return ["the door"] if obj["tone"] == "door" else []

    def actions(self):
        async def ring(ctx, job, obj, values):
            job.log(f"{obj['tone']} x{values['count']} by {ctx.user}")
            return {} if values["count"] == 13 else {"sound": obj["tone"] * values["count"]}

        async def would(ctx, obj, values):
            out = api.Simulation()
            (out.stop if values["count"] > 9 else out.ok)(f"{values['count']} rings")
            return out

        async def loud(ctx, obj, values):
            return "admin" if values["count"] > 5 else "developer"
        count = api.Field("count", "Count", kind="number", default=1)
        return [api.Action("ring", "Ring", ring, would, role="developer", role_for=loud, params=(count,),
                           inputs=(api.Port("count", api.TEXT),), outputs=(api.Port("sound", api.TEXT, "Sound"),)),
                api.Action("sign", "Sign", ring, would, role="developer", params=(count,), signed=True)]


@pytest.fixture
def bell():
    registry.set_registry(registry.load(entry_points=[FakeEntryPoint("bell", Bell)]))
    yield registry.registry().get("bell")
    registry.set_registry(None)


@pytest.fixture
def engine(bell, tmp_path):
    return Engine(tmp_path / "objects", JobManager(tmp_path / "jobs"), {"git": None},
                  lambda user: "dan@example.com" if user == "dan" else "")


def test_the_structure_names_no_type():
    """A new type changes nothing in the engine: only registry.py lists them."""
    folder = Path(objects_package.__file__).parent
    types = [p.name for p in folder.iterdir() if (p / "__init__.py").is_file()]
    assert types
    # whole words (a workspace is no space)
    named = re.compile(r"(?<![a-z])(" + "|".join(types) + r")s?(?![a-z])")
    for file in ("api.py", "engine.py", "store.py", "routes.py"):
        tree = ast.parse((folder / file).read_text())
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and n.body and isinstance(n.body[0], ast.Expr)}
        for node in ast.walk(tree):
            words = [getattr(node, a, None) for a in ("id", "attr", "module", "name")]
            if isinstance(node, ast.Constant) and id(node) not in docs:
                words.append(node.value)
            for word in words:
                assert not (isinstance(word, str) and named.search(word.lower())), (file, word)
    templates = folder.parent / "templates"
    for name in ("objects.html", "object.html", "_object_form.html", "_object_fields.html"):
        assert not named.search((templates / name).read_text().lower()), name


def test_an_outside_type_imports_only_the_contract(bell):
    assert bell is not None
    assert {i.name: i.source for i in registry.registry().found}["bell"] == "unknown package"


@pytest.mark.parametrize("change, error", [
    ({"api_version": 9}, "written for object API 9"),
    ({"needs": ("moon",)}, "needs moon"),
    ({"fields": lambda self: [api.Field("name", "Name")]}, "field name is a key of OmniaCLI"),
    ({"actions": lambda self: [api.Action("X", "X", None, None)]}, "action id 'X'"),
    ({"describe": lambda self, ctx, obj: None}, "describe must be async def"),
])
def test_a_type_that_breaks_the_contract_is_left_out(change, error):
    found = registry.load(entry_points=[FakeEntryPoint("bell", type("Bad", (Bell,), change))])
    assert found.get("bell") is None and error in found.why_missing("bell")
    assert found.get("repository") is not None


async def test_an_object_is_kept_changed_and_deleted(engine, bell):
    await engine.save(bell, "", "front", {"tone": "ding", "label": "The front one"})
    assert engine.file(bell).stat().st_mode & 0o777 == 0o600
    record = engine.record(bell, "front")
    assert (record.workspace, record.label, record.value["tone"]) == ("main", "The front one", "ding")
    with pytest.raises(Refused, match="already"):
        await engine.save(bell, "", "front", {"tone": "dong"})
    with pytest.raises(api.ConfigError, match="no workspace guest"):
        await engine.save(bell, "", "other", {"tone": "dong", "workspace": "guest"})
    with pytest.raises(api.ConfigError, match="is not a name"):
        await engine.save(bell, "", "../x", {"tone": "dong"})
    await engine.save(bell, "front", "back", {"tone": "door"})
    assert list(engine.records(bell)) == ["back"]
    with pytest.raises(Refused, match="in use, it is not deleted: the door"):
        await engine.delete(bell, "back")
    await engine.save(bell, "back", "back", {"tone": "ding"})
    await engine.delete(bell, "back")
    assert engine.records(bell) == {}
    with pytest.raises(NotFound):
        await engine.delete(bell, "back")


async def test_an_object_written_wrong_is_kept_as_it_is(engine, bell):
    engine.folder.mkdir()
    engine.file(bell).write_text("objects:\n  bad: {pitch: 3}\n  good: {tone: ding}\n")
    assert engine.records(bell)["bad"].error == "bad: no tone"
    await engine.save(bell, "", "new", {"tone": "dong"})
    assert store.yaml.safe_load(engine.file(bell).read_text())["objects"]["bad"] == {"pitch": 3}
    with pytest.raises(Refused, match="cannot be used"):
        engine.record(bell, "bad")


async def ended(job):
    while not job.finished_flag:
        await asyncio.sleep(0.01)
    return job


async def test_an_action_is_simulated_and_run_as_a_job(engine, bell):
    await engine.save(bell, "", "front", {"tone": "ding"})
    record = engine.record(bell, "front")
    ring = engine.action(bell, record, "ring")
    done = await engine.simulate(bell, record, ring, DEV, raw={"count": "2"})
    assert done.lines == [("ok", "2 rings")] and done.possible and not engine.jobs.jobs
    assert not (await engine.simulate(bell, record, ring, ADMIN, raw={"count": 10})).possible
    job = await ended(await engine.start(bell, record, ring, DEV, raw={"count": 2}))
    assert job.status == "success" and job.instances == ["object/bell/front"] and job.servers == []
    assert job.result["outputs"] == {"sound": "dingding", "outcome": "success"}
    # an output declared and not given is a failure
    job = await ended(await engine.start(bell, record, ring, ADMIN, raw={"count": 13}))
    assert job.status == "failed" and "gave no sound" in job.error
    for user, raw, refused in ((VIEWER, {}, "developer role"), (DEV, {"count": 6}, "admin role")):
        with pytest.raises(Forbidden, match=refused):
            await engine.start(bell, record, ring, user, raw=raw)
    with pytest.raises(api.ActionRefused, match="not a whole number"):
        await engine.start(bell, record, ring, DEV, raw={"count": "two"})
    with pytest.raises(Refused, match="for the whole bell"):
        engine.action(bell, record, "ring", "x")
    # who signs has an email, and is a person
    sign = engine.action(bell, record, "sign")
    assert (await ended(await engine.start(bell, record, sign, DEV))).status == "success"
    with pytest.raises(Refused, match="ann has no email"):
        await engine.start(bell, record, sign, ADMIN)
    with pytest.raises(Refused, match="a user who logs in"):
        await engine.start(bell, record, sign, Principal("dan", "admin", "link"))


async def test_the_pages_and_the_api_serve_any_type(bell, client):  # noqa: F811
    head = {"Authorization": AUTH, "Origin": f"http://{HOST}"}
    page = await client.get("/objects/bell", headers=head)
    assert page.status_code == 200 and "Bells" in page.text and "Propose from what is there" not in page.text
    done = await client.post("/api/objects/bell/save", headers=head, json={
        "name": "front", "data": {"tone": "<b>", "times": [{"at": "noon"}]}})
    assert done.json() == {"ok": True, "name": "front"}
    page = await client.get("/objects/bell/front", headers=head)
    assert page.status_code == 200 and "Ring" in page.text and "<b>" not in page.text.split("<main")[1].split("<script")[0]
    fields = await client.get("/objects/bell/front/ring/fields", headers=head)
    assert 'data-k="count"' in fields.text
    url = "/api/objects/bell/front/ring/"
    assert (await client.post(url + "simulate", headers=head, json={"values": {"count": 3}})).json() == {
        "possible": True, "lines": [{"level": "ok", "text": "3 rings"}], "outputs": {}}
    job = (await client.post(url + "run", headers=head, json={"values": {"count": 3}})).json()["job"]
    assert (await wait_job(client, job))["status"] == "success"
    types = {t["name"]: t for t in (await client.get("/api/objects", headers=head)).json()["types"]}
    assert [o["key"] for o in types["bell"]["actions"][0]["outputs"]] == ["sound", "outcome"]
    for path, code in (("/objects/moon", 404), ("/objects/bell/none", 404)):
        assert (await client.get(path, headers=head)).status_code == code
    bad = await client.post("/api/objects/bell/save", headers=head, json={"name": "x", "data": {}})
    assert bad.status_code == 400 and bad.json()["error"] == "x: no tone"
