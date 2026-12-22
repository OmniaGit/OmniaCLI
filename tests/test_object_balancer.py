# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Balancer and the Squad as objects (machinebalance.py, objects/balancer,
objects/squad): one of several machines, and all of them, here and on a link."""
import asyncio

import pytest
import yaml

from omniacli import machinebalance, metrics
from omniacli.machinebalance import BUSY, FREE, OUT, Candidate, choose, load_of
from omniacli.virtualmachines import parse_machine_ref

from .test_vbox import auth, client, fake_vbox, wait_job  # noqa: F401 (fixtures)
from .test_virtualmachines import _job, _post, linked  # noqa: F401 (fixtures)


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(machinebalance, "WAIT", 0.02)


def candidate(name, state=FREE, load=None):
    return Candidate(parse_machine_ref(name, "test"), state, load=load)


@pytest.mark.parametrize("found, expected", [
    ([("a", FREE, 80), ("office:b", FREE, 20)], "office:b"),
    # within 10 points: this computer's first, wherever it is in the list
    ([("office:b", FREE, 20), ("a", FREE, 29)], "a"),
    ([("office:b", FREE, 20), ("lab:c", FREE, 15)], "office:b"),
    ([("a", BUSY, 1), ("office:b", FREE, 99)], "office:b"),
    # a load not known counts as the highest
    ([("a", FREE, None), ("office:b", FREE, 60)], "office:b"),
    ([("a", FREE, None), ("office:b", OUT, 1)], "a"),
    ([("a", BUSY, 1), ("office:b", OUT, 1)], None),
])
def test_which_machine_is_chosen(found, expected):
    chosen = choose([candidate(*one) for one in found])
    assert (chosen.name if chosen else None) == expected


def test_the_load_of_a_computer(tmp_path):
    assert load_of([]) is None and load_of([{"t": 1, "cpu": None}]) is None
    # the last minute only, the higher of the two
    assert load_of([{"cpu": 100, "mem": 100}] * 5 + [{"cpu": 10, "mem": 40}] * 12) == 40
    assert load_of([{"cpu": 30}] * 3) == 30  # an OmniaCLI that does not tell its memory
    (tmp_path / "meminfo").write_text("MemTotal: 1000 kB\nMemFree: 1 kB\nMemAvailable: 250 kB\n")
    assert metrics.memory_used(tmp_path) == 75.0 and metrics.memory_used(tmp_path / "none") is None


def head(c):
    return auth() | {"Origin": str(c.base_url)}


async def save(c, kind, name, original="", expect=200, **data):
    resp = await c.post(f"/api/objects/{kind}/save", headers=head(c),
                        json={"original": original, "name": name, "data": data})
    assert resp.status_code == expect, resp.text
    return resp.json()


async def ask(c, kind, name, action, what="run", headers=None, **values):
    resp = await c.post(f"/api/objects/{kind}/{name}/{action}/{what}", headers=headers or head(c),
                        json={"values": values})
    return {**resp.json(), "code": resp.status_code}


async def done(c, *args, **values):
    asked = await ask(c, *args, **values)
    assert "job" in asked, asked
    return await _job(c, asked["job"])


def loads(monkeypatch, here, there):
    """The load of the two computers: the one machine_series is asked by."""
    points = {id(here.settings): here_load(here), id(there.settings): here_load(there)}
    monkeypatch.setattr(metrics.Sampler, "machine_series", lambda self, since=0: points[id(self.settings)])


def here_load(c):
    return [{"t": 1, "cpu": c.load, "mem": c.load}]


def texts(simulation):
    return "\n".join(line["text"] for line in simulation["lines"])


def rows(*names):
    return [{"machine": n} for n in names]


async def test_the_least_loaded_does_it(linked, monkeypatch):  # noqa: F811
    here, there = linked
    here.load, there.load = 90, 10
    loads(monkeypatch, here, there)
    refused = await save(here, "balancer", "b", machines=rows("ghost"), expect=400)
    assert "There is no machine ghost" in refused["error"]
    assert "There is no link lab" in (await save(here, "balancer", "b", machines=rows("lab:x"), expect=400))["error"]
    assert "given twice" in (await save(here, "balancer", "b", machines=rows("build", "build"), expect=400))["error"]
    assert "at least one" in (await save(here, "balancer", "b", machines=[], expect=400))["error"]
    await save(here, "balancer", "builds", machines=rows("build", "office:build2"))
    page = (await here.get("/objects/balancer/builds", headers=auth())).text
    assert "office:build2 would take it" in page and "90%" in page and "10%" in page
    # the form offers the machines of the link too
    assert '["office:build2", "office:build2"]' in page
    would = await ask(here, "balancer", "builds", "run", "simulate", command="build")
    assert would["possible"] and "Now office:build2 would take it" in texts(would)
    data = await done(here, "balancer", "builds", "run", command="build")
    assert data["status"] == "success", data
    assert data["result"]["outputs"] == {"machine": "office:build2", "outcome": "success"}
    assert data["machines"] == ["office:build2"] and any("compiled" in line for line in data["lines"])
    there_job = await _job(there, data["result"]["linked"]["job"])
    assert there_job["title"] == "Build on build2" and there_job["source"] == "manual: link office (admin)"
    # a program, on the same load: here
    here.load = 15
    loads(monkeypatch, here, there)
    data = await done(here, "balancer", "builds", "script", script="/root/build.sh")
    assert data["status"] == "success" and data["result"]["outputs"]["machine"] == "build"
    # a command that failed is not run again elsewhere
    data = await done(here, "balancer", "builds", "script", script="/root/none.sh")
    assert data["status"] == "failed" and sum("takes it" in line for line in data["lines"]) == 1
    here.load = 90
    loads(monkeypatch, here, there)
    data = await done(here, "balancer", "builds", "script", script="/root/build.sh", args="--one 'two three'")
    assert data["status"] == "success" and data["result"]["outputs"]["machine"] == "office:build2"


async def test_busy_and_broken_machines_leave_their_place(linked, monkeypatch, fake_vbox):  # noqa: F811
    here, there = linked
    here.load = there.load = 10
    loads(monkeypatch, here, there)
    await save(here, "balancer", "builds", machines=rows("build", "office:build2"))
    first = (await ask(here, "balancer", "builds", "run", command="slow"))["job"]
    await until_line(here, first, "slow: started")
    second = (await ask(here, "balancer", "builds", "run", command="slow"))["job"]
    await until_line(here, second, "slow: started")
    assert (await _job(here, second, ("running",)))["machines"] == ["office:build2"]
    # the machine held is busy for its own page too
    machines = (await here.get("/api/virtual-machines", headers=auth())).json()["machines"]
    assert [m["busy"] for m in machines] == [True]
    assert "All are busy" in texts(await ask(here, "balancer", "builds", "run", "simulate", command="build"))
    third = (await ask(here, "balancer", "builds", "run", command="build"))["job"]
    await until_line(here, third, "waiting for the first that is free")
    fourth = (await ask(here, "balancer", "builds", "run", command="build"))["job"]
    await asyncio.sleep(0.1)
    assert "<span>2</span>" in (await here.get("/objects/balancer/builds", headers=auth())).text
    await _post(here, f"/jobs/{second}/stop")
    for one in (third, fourth):
        data = await _job(here, one)
        assert data["status"] == "success" and data["machines"] == ["office:build2"], data
    await _post(here, f"/jobs/{first}/stop")
    assert (await _job(here, first))["status"] == "stopped"
    # its VM gone: left out, the other does it; both gone: it fails, saying why
    for c, name in ((here, "build"), (there, "build2")):
        file = c.settings.virtual_machines_file
        machines = yaml.safe_load(file.read_text())
        machines[name]["vm"] = "ghost"
        file.write_text(yaml.safe_dump(machines))
        data = await done(here, "balancer", "builds", "run", command="build")
        if c is here:
            assert data["status"] == "success" and data["machines"] == ["office:build2"], data
    assert data["status"] == "failed" and "no machine can take it: build: it is missing" in data["error"]
    assert not (await ask(here, "balancer", "builds", "run", "simulate", command="build"))["possible"]


async def until_line(c, job, text):
    for _ in range(500):
        data = (await c.get(f"/api/jobs/{job}", headers=auth())).json()
        if any(text in line for line in data["lines"]):
            return data
        await asyncio.sleep(0.02)
    raise AssertionError(data)


async def test_a_machine_that_does_not_start_leaves_its_place(linked, monkeypatch):  # noqa: F811
    from omniacli.jobs import JobFailed
    from omniacli.vboxtype import VBoxLinux
    here, there = linked
    here.load, there.load = 90, 10
    loads(monkeypatch, here, there)
    await save(here, "balancer", "builds", machines=rows("build", "office:build2"))
    start, refused = VBoxLinux.start, ["build2"]

    async def broken(self, job, vm):
        if vm.name in refused:
            raise JobFailed("the host has no memory left")
        await start(self, job, vm)
    monkeypatch.setattr(VBoxLinux, "start", broken)
    data = await done(here, "balancer", "builds", "run", command="build")
    assert data["status"] == "success" and data["result"]["outputs"]["machine"] == "build", data
    assert any("FAILED to start office:build2" in line for line in data["lines"])
    # nor does either: told, and the machines are free again
    await _post(here, "/api/virtual-machines/build/shutdown")
    refused.append("build")
    for _ in range(100):
        if not (await here.get("/api/virtual-machines", headers=auth())).json()["machines"][0]["busy"]:
            break
        await asyncio.sleep(0.02)
    data = await done(here, "balancer", "builds", "run", command="build")
    assert data["status"] == "failed" and data["error"].count("no memory left") == 2, data
    assert not (await here.get("/api/virtual-machines", headers=auth())).json()["machines"][0]["busy"]


async def test_a_squad_is_done_by_all(linked, monkeypatch):  # noqa: F811
    here, there = linked
    here.load = there.load = 10
    loads(monkeypatch, here, there)
    await save(here, "balancer", "office", machines=rows("office:build2"))
    twice = [{"member": "machine:build"}, {"member": "machine:build"}]
    assert "a title of its own" in (await save(here, "squad", "all", members=twice, expect=400))["error"]
    assert "There is no balancer x" in (await save(here, "squad", "all", members=[{"member": "balancer:x"}],
                                                   expect=400))["error"]
    await save(here, "squad", "all", members=[
        {"member": "machine:build", "title": "One", "args": "--one"},
        {"member": "machine:build", "title": "Two", "args": "--two"}, {"member": "balancer:office"}])
    would = await ask(here, "squad", "all", "script", "simulate", script="/root/build.sh", args="-v")
    assert would["possible"] and "One: It runs /root/build.sh -v --one" in texts(would)
    assert "office: Now office:build2 would take it" in texts(would)
    data = await done(here, "squad", "all", "run", command="build")
    assert data["status"] == "success", data
    report = data["result"]["outputs"]["report"]
    assert [(r["member"], r["ended"], r["machine"]) for r in report] == [
        ("One", "ok", "build"), ("Two", "ok", "build"), ("office", "ok", "office:build2")]
    assert (await _job(here, report[0]["job"]))["source"] == f"squad all: {data['id']}"
    # one fails: the others go on, and the report says each
    await save(here, "squad", "all", "all", members=[
        {"member": "machine:build", "title": "One", "command": "none"}, {"member": "balancer:office"}])
    data = await done(here, "squad", "all", "run", command="build")
    assert data["status"] == "failed" and data["error"] == "1 of 2 failed: One"
    assert [r["ended"] for r in data["result"]["report"]][1] == "ok"
    # stopped: stopped in all
    await save(here, "squad", "all", "all", members=[{"member": "machine:build"}, {"member": "balancer:office"}])
    job = (await ask(here, "squad", "all", "run", command="slow"))["job"]
    data = await until_line(here, job, "office: the job")
    ids = [line.split("the job ")[1] for line in data["lines"] if ": the job " in line]
    for one in ids:
        await until_line(here, one, "slow: started")
    await _post(here, f"/jobs/{job}/stop")
    assert [(await _job(here, one))["status"] for one in (job, *ids)] == ["stopped"] * 3


async def test_what_is_named_follows_and_stays(linked, monkeypatch):  # noqa: F811
    here, there = linked
    await save(here, "balancer", "builds", machines=rows("build"))
    await save(here, "squad", "all", members=[{"member": "machine:build"}, {"member": "balancer:builds"}])
    page = (await here.get("/objects/machine/build", headers=auth())).text
    assert "balancer builds" in page and "squad all" in page
    resp = await here.post("/api/virtual-machines/build/delete", headers=head(here))
    assert resp.status_code == 400 and "balancer builds; squad all" in resp.json()["error"]
    resp = await here.post("/api/objects/balancer/builds/delete", headers=head(here))
    assert "is in use, it is not deleted: squad all" in resp.json()["error"]
    resp = await here.post("/api/virtual-machines/save", headers=head(here), json={
        "original": "build", "name": "maker", "type": "vbox_linux", "values": {"vm": "debian13", "settle": 0}})
    assert resp.status_code == 200, resp.text
    await save(here, "balancer", "makers", "builds", machines=rows("maker"))
    listed = {k: (await here.get(f"/api/objects/{k}", headers=auth())).json()["objects"] for k in ("balancer", "squad")}
    assert [(o["name"], o["machines"]) for o in listed["balancer"]] == [("makers", [{"machine": "maker"}])]
    assert [o["members"] for o in listed["squad"]] == [[{"member": "machine:maker"}, {"member": "balancer:makers"}]]


async def test_a_developer_runs_commands_only(client, fake_vbox):  # noqa: F811
    data = fake_vbox()
    data["vms"][0].update(root_password="s3cret", scripts={"/b.sh": {"output": "compiling"}})
    fake_vbox(vms=data["vms"])
    await client.post("/api/virtual-machines/save", headers=auth(), json={
        "name": "build", "type": "vbox_linux", "values": {"vm": "debian13", "settle": 0}, "guest_user": "root",
        "guest_password": "s3cret", "commands": {"build": {"script": "/b.sh"}}})
    for kind, name, more in (("balancer", "b", {"machines": rows("build")}),
                             ("squad", "p", {"members": [{"member": "balancer:b"}]})):
        resp = await client.post(f"/api/objects/{kind}/save", headers=auth(),
                                 json={"original": "", "name": name, "data": more})
        assert resp.status_code == 200, resp.text
        asked = await ask(client, kind, name, "run", headers=auth("dev"), command="build")
        assert (await wait_job(client, asked["job"]))["status"] == "success"
        assert (await ask(client, kind, name, "script", headers=auth("dev"), script="/b.sh"))["code"] == 403
