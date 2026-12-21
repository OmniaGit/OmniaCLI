# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Space as an object (omniacli/objects/space): who reaches it, its size,
the direction of its syncs, and its files from a space to another."""
import base64

import yaml

from omniacli import vmshares

from .conftest import PASSWORD
from .test_app import HOST, client, wait_job  # noqa: F401 (the client fixture)
from .test_sharesync import _h, _sync, pair  # noqa: F401 (the pair fixture)


def as_user(name):
    return {"Authorization": "Basic " + base64.b64encode(f"{name}:{PASSWORD}".encode()).decode(),
            "Origin": f"http://{HOST}"}


async def make(client, name, original="", expect=200, **data):  # noqa: F811
    resp = await client.post("/api/objects/space/save", headers=as_user("admin"),
                             json={"original": original, "name": name, "data": data})
    assert resp.status_code == expect, resp.text
    return resp.json()


async def ask(client, space, action, user="dev", what="run", **values):  # noqa: F811
    resp = await client.post(f"/api/objects/space/{space}/{action}/{what}", headers=as_user(user),
                             json={"values": values})
    data = resp.json()
    return await wait_job(client, data["job"]) if "job" in data else {**data, "code": resp.status_code}


def folder(env):
    return vmshares.load(env["settings"].vm_shares_file).folder


def texts(done):
    return "\n".join(line["text"] for line in done["lines"])


async def test_a_new_space_is_the_admins_only(env, client):  # noqa: F811
    assert "No user ghost" in (await make(client, "docs", users=[{"user": "ghost"}], expect=400))["error"]
    assert "given twice" in (await make(client, "docs", users=[{"user": "dev"}, {"user": "dev"}], expect=400))["error"]
    await make(client, "docs", label="The documents")
    kept = yaml.safe_load(env["settings"].vm_shares_file.read_text())["shares"]
    assert kept == {"docs": {"scope": "local", "label": "The documents", "machines": {}}}
    (folder(env) / "docs" / "a.txt").write_text("one")
    for user in ("dev", "viewer"):
        assert (await client.get("/api/objects/space", headers=as_user(user))).json()["objects"] == []
        for path in ("/objects/space/docs", "/vms/shares/docs", "/api/vm-shares/docs/files",
                     "/api/vm-shares/docs/files/download?path=a.txt"):
            assert (await client.get(path, headers=as_user(user))).status_code == 404, path
    page = (await client.get("/objects/space", headers=as_user("admin"))).text
    # its form offers the users who are no admins
    assert '"dev"' in page and 'id="object-new"' in page and '["admin", "admin"]' not in page
    page = (await client.get("/objects/space", headers=as_user("dev"))).text
    assert 'id="object-new"' not in page and "docs" not in page


async def test_a_user_reads_or_writes(env, client):  # noqa: F811
    await make(client, "docs", users=[{"user": "viewer", "access": "write"}, {"user": "dev", "access": "read"}])
    root, api = folder(env) / "docs", "/api/vm-shares/docs/files"
    (root / "a.txt").write_text("one")
    (root / "out").symlink_to(env["tmp"])
    for user in ("viewer", "dev"):
        assert (await client.get(f"{api}/download?path=a.txt", headers=as_user(user))).text == "one"
        # what an admin's link leads to was not given to them
        assert (await client.get(f"{api}?path=out", headers=as_user(user))).status_code == 403
        resp = await client.post(f"{api}/upload?name=b.txt", headers=as_user(user), content=b"b")
        assert resp.status_code == 403 and "does not write in it" in resp.json()["error"]
        assert (await client.post(f"{api}/delete", headers=as_user(user), json={"path": "a.txt"})).status_code == 403
    page = (await client.get("/vms/shares/docs", headers=as_user("dev"))).text
    assert "data-readonly" in page
    # the user role reads, whatever it was given; the page says so
    assert "needs the developer role" in (await client.get("/objects/space/docs", headers=as_user("admin"))).text
    await make(client, "docs", "docs", users=[{"user": "dev", "access": "write"}])
    assert (await client.get(api, headers=as_user("viewer"))).status_code == 404
    assert (await client.post(f"{api}/upload?name=b.txt", headers=as_user("dev"), content=b"b")).status_code == 200
    assert (await client.get(f"{api}?path=out", headers=as_user("admin"))).status_code == 200
    # a user deleted: another of that name starts with nothing
    await client.post("/api/access/users/save", headers=as_user("admin"),
                      json={"name": "anna", "role": "developer", "password": "a-long-password", "new": True})
    await make(client, "docs", "docs", users=[{"user": "anna", "access": "write"}])
    assert (await client.post("/api/access/users/delete", headers=as_user("admin"),
                              json={"name": "anna"})).status_code == 200
    assert "users" not in yaml.safe_load(env["settings"].vm_shares_file.read_text())["shares"]["docs"]


async def test_its_size_limit(env, client):  # noqa: F811
    assert "whole number" in (await make(client, "docs", limit_gb="lots", expect=400))["error"]
    await make(client, "docs", limit_gb="1")
    root = folder(env) / "docs"
    with open(root / "big.bin", "wb") as fh:
        fh.truncate((1 << 30) - 10)
    api = "/api/vm-shares/docs/files/upload"
    resp = await client.post(f"{api}?name=a.txt", headers=as_user("admin"), content=b"x" * 50)
    assert resp.status_code == 507 and "of its 1 GB" in resp.json()["error"]
    assert (await client.post(f"{api}?name=a.txt", headers=as_user("admin"), content=b"x" * 5)).status_code == 200
    await make(client, "src", users=[])
    (folder(env) / "src" / "c.txt").write_bytes(b"c" * 50)
    done = await ask(client, "src", "copy", "admin", "simulate", path="c.txt", to="docs")
    assert not done["possible"] and "of its 1 GB" in texts(done)


async def test_files_copied_to_another_space(env, client):  # noqa: F811
    await make(client, "src", users=[{"user": "dev", "access": "read"}])
    await make(client, "dst", users=[{"user": "dev", "access": "read"}])
    src, dst = folder(env) / "src", folder(env) / "dst"
    (src / "out").mkdir()
    (src / "out" / "a.exe").write_text("new")
    (src / "out" / "b.txt").write_text("same")
    (src / "out" / "link").symlink_to("/etc/passwd")
    # to write there is needed: it is not even offered
    assert "not one of the choices" in (await ask(client, "src", "copy", path="out", to="dst"))["error"]
    await make(client, "dst", "dst", users=[{"user": "dev", "access": "write"}])
    (dst / "in" / "out").mkdir(parents=True)
    (dst / "in" / "out" / "a.exe").write_text("old")
    (dst / "in" / "out" / "b.txt").write_text("same")
    asked = {"path": "out", "to": "dst", "folder": "in"}
    done = await ask(client, "src", "copy", what="simulate", **asked)
    assert not done["possible"] and "different in dst and are not replaced: in/out/a.exe" in texts(done)
    job = await ask(client, "src", "copy", **asked)
    assert job["status"] == "failed" and (dst / "in" / "out" / "a.exe").read_text() == "old"
    done = await ask(client, "src", "copy", what="simulate", replace=True, **asked)
    assert done["possible"] and "are there already, the same" in texts(done)
    job = await ask(client, "src", "copy", replace=True, **asked)
    assert job["status"] == "success" and job["result"]["outputs"]["files"] == ["dst/in/out/a.exe"]
    assert (dst / "in" / "out" / "a.exe").read_text() == "new" and not (dst / "in" / "out" / "link").exists()
    assert sorted(p.name for p in (dst / "in" / "out").iterdir()) == ["a.exe", "b.txt"]
    for bad in ("../x", "nope", "out/link"):
        assert "error" in await ask(client, "src", "copy", what="run", path=bad, to="dst") or \
            (await ask(client, "src", "copy", path=bad, to="dst"))["status"] == "failed"
    # one named file deleted, never a folder
    assert "error" in await ask(client, "src", "delete-file", path="out/b.txt") or (src / "out" / "b.txt").exists()
    done = await ask(client, "dst", "delete-file", what="simulate", path="in/out/b.txt")
    assert done["possible"] and (dst / "in" / "out" / "b.txt").exists()
    assert (await ask(client, "dst", "delete-file", path="in/out/b.txt"))["status"] == "success"
    assert not (dst / "in" / "out" / "b.txt").exists()
    assert (await ask(client, "dst", "delete-file", what="simulate", path="in"))["possible"] is False


async def test_a_space_of_before_keeps_its_machines(env, client):  # noqa: F811
    file = env["settings"].vm_shares_file
    file.write_text(yaml.safe_dump({"shares": {"old": {"scope": "local", "letter": "S"}}}))
    page = (await client.get("/objects/space/old", headers=as_user("admin"))).text
    assert "Written before the accesses" in page
    await make(client, "new")
    assert "machines" not in yaml.safe_load(file.read_text())["shares"]["old"]
    await make(client, "old", "old", letter="S")
    assert yaml.safe_load(file.read_text())["shares"]["old"]["machines"] == {}
    (folder(env) / "old").mkdir(exist_ok=True)
    (folder(env) / "old" / "a.txt").write_text("kept")
    done = await client.post("/api/objects/space/old/delete", headers=as_user("admin"))
    assert done.status_code == 200 and (folder(env) / "old" / "a.txt").exists()
    # what a build syncs keeps its space
    env["settings"].builds_file.write_text(yaml.safe_dump({"api": {
        "build_on": ["build"], "sync": ["new/api"], "script": {"program": "/bin/true"}}}))
    done = await client.post("/api/objects/space/new/delete", headers=as_user("admin"))
    assert done.status_code == 400 and "in use" in done.json()["error"]


async def test_a_sync_in_one_direction(pair):  # noqa: F811
    here, there = pair

    async def direction(way):
        resp = await here.post("/api/vm-shares/save", headers=_h(here), json={
            "original": "build", "name": "build", "directions": {"office": way}})
        assert resp.status_code == 200, resp.text

    async def would():
        resp = await here.post("/api/objects/space/build/sync/simulate", headers=_h(here),
                               json={"values": {"link": "office"}})
        return texts(resp.json())
    (here.root / "a.txt").write_text("a")
    await direction("receive")
    assert "is made there" in await would() and not there.root.exists()
    assert "1 files are not sent, the sync goes one way: a.txt" in await would()
    data = await _sync(here)
    assert data["result"]["sync"]["sent"] == 0 and "left as they are" in "\n".join(data["lines"])
    assert "no machine nor user there sees it until its admin says so" in "\n".join(data["lines"])
    await direction("both")
    assert "1 files sent: a.txt" in await would()
    await _sync(here)
    # changed on both sides, only received: ours stays and is not sent, theirs comes beside, once
    await direction("receive")
    (here.root / "a.txt").write_text("mine")
    (there.root / "a.txt").write_text("theirs")
    assert "changed on both sides, both versions are kept here: a.txt" in await would()
    data = await _sync(here)
    [copy] = data["result"]["sync"]["conflicts"]
    assert (here.root / copy).read_text() == "theirs"
    assert (here.root / "a.txt").read_text() == "mine" and (there.root / "a.txt").read_text() == "theirs"
    assert (await _sync(here))["result"]["sync"]["conflicts"] == []
    # only sent: what is new there stays there
    await direction("send")
    (there.root / "b.txt").write_text("b")
    data = await _sync(here)
    assert data["result"]["sync"]["received"] == 0 and not (here.root / "b.txt").exists()
    assert (there.root / "a.txt").read_text() == "mine"


async def test_the_machine_of_a_command_sees_the_space_made_for_it(pair):  # noqa: F811
    here, there = pair
    there.app.state  # an OmniaCLI of its own
    resp = await there.post("/api/vm-shares/build/sync/join?machine=ghost", headers=_h(there))
    assert resp.json() == {"created": True, "machine": False}
    [made] = (await there.get("/api/vm-shares", headers=_h(there))).json()["shares"]
    assert made["machines"] == []


async def test_a_space_on_a_folder_that_is_there(env, client, tmp_path):  # noqa: F811
    own = tmp_path / "software"
    assert "no folder" in (await make(client, "software", own_folder=str(own), expect=400))["error"]
    (own / "App").mkdir(parents=True)
    (own / "App" / "a.txt").write_text("one")
    await make(client, "software", own_folder=str(own) + "/")
    config = vmshares.load(env["settings"].vm_shares_file)
    assert config.path("software") == own and not (config.folder / "software").exists()
    got = await client.get("/api/vm-shares/software/files?path=App", headers=as_user("admin"))
    assert [e["name"] for e in got.json()["entries"]] == ["a.txt"]
    # of one space only, never OmniaCLI's
    for other in (own / "App", tmp_path if tmp_path != own else own, config.folder.parent):
        assert "a folder of its own" in (await make(client, "other", own_folder=str(other), expect=400))["error"]
    assert "full path" in (await make(client, "other", own_folder="/", expect=400))["error"]
    # it keeps its folder, whatever its name
    assert "keeps its folder" in (await make(client, "software", original="software", expect=400))["error"]
    await make(client, "sw", original="software", own_folder=str(own))
    assert vmshares.load(env["settings"].vm_shares_file).path("sw") == own and (own / "App" / "a.txt").is_file()
    # gone (a disk not mounted): said, not made again
    own.rename(tmp_path / "away")
    got = await client.get("/api/vm-shares/sw/files", headers=as_user("admin"))
    assert got.status_code == 409 and "is not there" in got.text and not own.exists()
    (tmp_path / "away").rename(own)
    resp = await client.post("/api/vm-shares/sw/delete", headers=as_user("admin"))
    assert resp.json()["kept"] == str(own) and (own / "App" / "a.txt").is_file()
