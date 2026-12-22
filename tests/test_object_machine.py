# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The virtual machine as an object (omniacli/objects/machine), against the
fake VBoxManage: the jobs of its page, for developers too."""
import pytest

from .test_vbox import auth, client, fake_vbox, wait_job  # noqa: F401 (fixtures)


@pytest.fixture
async def call(client, fake_vbox):  # noqa: F811
    data = fake_vbox()
    data["vms"][0].update(guest_user="builder", root_password="s3cret",
                          scripts={"/b.sh": {"output": "compiling"}, "/bad.sh": {"output": "broke", "exit": 3},
                                   "/slow.sh": {"output": "slow", "sleep": 2}})
    fake_vbox(vms=data["vms"])
    for body in ({"name": "build", "type": "vbox_linux", "label": "The build VM", "values": {"vm": "debian13"},
                  "guest_user": "builder", "guest_password": "s3cret", "backup_vm": "",
                  "commands": {"build": {"script": "/b.sh", "args": "--release", "label": "Build"},
                               "bad": {"script": "/bad.sh"}}},
                 {"name": "other", "type": "vbox_linux", "values": {"vm": "old"}, "backup_vm": "build"}):
        resp = await client.post("/api/virtual-machines/save", headers=auth(), json=body)
        assert resp.status_code == 200, resp.text

    async def call(action, what="run", user="admin", name="build", **values):
        resp = await client.post(f"/api/objects/machine/{name}/{action}/{what}", headers=auth(user),
                                 json={"values": values})
        data = resp.json()
        if what == "run" and "job" in data:
            return await wait_job(client, data["job"])
        return {**data, "code": resp.status_code}
    return call


def texts(done):
    return "\n".join(line["text"] for line in done["lines"])


async def test_a_developer_uses_a_machine_an_admin_defined(client, call, fake_vbox):  # noqa: F811
    page = (await client.get("/objects/machine/build", headers=auth("dev"))).text
    assert "The build VM" in page and "/b.sh" in page and "--release" not in page and "Used in" in page
    assert 'data-object-action="run"' in page and 'data-object-action="script"' not in page
    # changed by an admin, on its page
    assert 'id="object-change"' not in page and 'id="machine-dialog"' not in page
    assert 'id="object-change"' in (await client.get("/objects/machine/build", headers=auth())).text
    assert 'href="/jobs?machine=build"' in page
    done = await call("run", "simulate", user="dev", command="build")
    assert done["possible"] and "is stopped: it is started" in texts(done) and "It runs /b.sh --release" in texts(done)
    assert fake_vbox()["vms"][0]["state"] == "poweroff"
    job = await call("run", user="dev", command="build")
    assert job["status"] == "success", job
    assert (job["title"], job["machines"], job["kind"]) == ("Build on build", ["build"], "machine")
    assert job["result"]["outputs"] == {"outcome": "success"} and fake_vbox()["vms"][0]["ran"] == [["/b.sh", "--release"]]
    assert (await call("run", user="dev", command="bad"))["status"] == "failed"
    assert "not one of the choices" in (await call("run", user="dev", command="none"))["error"]
    for action, values in (("poweroff", {}), ("script", {"script": "/b.sh"})):
        assert (await call(action, user="dev", **values))["code"] == 403
        assert (await call(action, "simulate", **values))["possible"]


async def test_start_and_shut_down(call, fake_vbox):  # noqa: F811
    assert "stopped already" in texts(await call("shutdown", "simulate"))
    assert (await call("start", user="dev"))["status"] == "success"
    assert "running already" in texts(await call("start", "simulate"))
    assert "is lost" in texts(await call("restart", "simulate"))
    assert (await call("shutdown", user="dev"))["status"] == "success"
    assert fake_vbox()["vms"][0]["state"] == "poweroff"


async def test_what_a_machine_is_used_by_and_a_copy_without_links(client, call):  # noqa: F811
    page = (await client.get("/objects/machine/build", headers=auth())).text
    assert "backup of other" in page and 'data-object-action="copy"' not in page
    assert (await call("copy", "simulate"))["code"] == 404
    listed = (await client.get("/api/objects/machine", headers=auth("dev"))).json()["objects"]
    assert {o["name"]: o["label"] for o in listed} == {"build": "The build VM", "other": ""}


async def test_the_list_and_the_page_show_the_load_and_the_job(client, call):  # noqa: F811
    import asyncio
    listed = (await client.get("/objects/machine", headers=auth())).text
    # the load widget in each row, and the rows remembered for the page's previous and next
    assert 'data-vm="build"' in listed and 'data-nav="build"' in listed and '<span class="machine-row"' in listed
    assert "OmniaLoad.byName(" in listed and '"/api/virtual-machines/load"' in listed
    page = (await client.get("/objects/machine/build", headers=auth())).text
    assert 'id="object-load"' in page and "machine-row" in page
    # a developer may not read the load: no widget for them
    assert '<span class="machine-row"' not in (await client.get("/objects/machine", headers=auth("dev"))).text
    # the job that works on it, in the load
    started = await client.post("/api/objects/machine/build/script/run", headers=auth(),
                                json={"values": {"script": "/slow.sh"}})
    job = started.json()["job"]
    for _ in range(100):
        found = (await client.get("/api/virtual-machines/load", headers=auth())).json()["machines"]["build"]["job"]
        if found:
            break
        await asyncio.sleep(0.05)
    assert found and found["id"] == job, found
    assert (await wait_job(client, job))["status"] == "success"
    assert (await client.get("/api/virtual-machines/load", headers=auth())).json()["machines"]["build"]["job"] is None
