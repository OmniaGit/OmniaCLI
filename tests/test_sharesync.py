# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A shared space synced with a linked OmniaCLI (sharesync.py)."""

import datetime
import os

import pytest
import yaml

from omniacli import sharesync
from omniacli.sharefiles import FileRefused

from .test_vbox import auth


def test_classify():
    c = sharesync.classify
    assert c("a", "a", None) == "same"
    assert c("b", "a", "a") == "send"        # changed here
    assert c("a", "b", "a") == "receive"     # changed there
    assert c("b", "c", "a") == "conflict"    # changed on both sides
    assert c("b", "c", None) == "conflict"   # both made before a first sync
    assert c("a", None, None) == "send"      # new here
    assert c("a", None, "a") == "here"       # deleted there: stays deleted there
    assert c("b", None, "a") == "send"       # deleted there, changed here since
    assert c(None, "a", None) == "receive"
    assert c(None, "a", "a") == "there"      # deleted here: stays deleted here
    assert c(None, "b", "a") == "receive"
    assert c(None, None, "a") == "same"


def test_manifest_and_its_hashes(tmp_path):
    root = tmp_path / "space"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "run.bat").write_bytes(b"echo 1\r\n")
    (root / "top.txt").write_text("top")
    (root / "top.txt.remote-20261213-101500").write_text("theirs")
    (root / ".x.part").write_text("half")
    (tmp_path / "big").mkdir()
    (tmp_path / "big" / "huge.bin").write_text("not synced")
    (root / "big").symlink_to(tmp_path / "big")
    (root / "one.lnk").symlink_to(root / "top.txt")
    cache = sharesync.HashCache(tmp_path / "state" / "hashes.json")
    found = sharesync.manifest(root, cache)
    assert sorted(found["files"]) == ["bin/run.bat", "top.txt"]
    assert found["dirs"] == ["bin"]
    assert found["files"]["top.txt"]["sha256"] == sharesync.file_sha256(root / "top.txt")
    cache.save()
    # unchanged: not read again
    again = sharesync.HashCache(tmp_path / "state" / "hashes.json")
    again.entries["top.txt"][3] = "remembered"
    assert sharesync.manifest(root, again)["files"]["top.txt"]["sha256"] == "remembered"
    # one level of a folder; a folder that is a link: nothing
    assert sorted(sharesync.manifest(root, cache, "", 1)["files"]) == ["top.txt"]
    assert sharesync.manifest(root, cache, "big")["files"] == {}
    with pytest.raises(FileRefused):
        sharesync.manifest(root, cache, "../x")
    # a file gone is forgotten
    (root / "bin" / "run.bat").unlink()
    sharesync.manifest(root, cache)
    assert "bin/run.bat" not in cache.entries


def test_receiving_and_resolve(tmp_path):
    root = tmp_path / "space"
    root.mkdir()
    data = b"new content"
    sha = __import__("hashlib").sha256(data).hexdigest()
    got = sharesync.Receiving(root, "a/b/c.txt", sha, "", 1_700_000_000.0)
    got.write(data)
    assert got.finish() == root / "a" / "b" / "c.txt"
    assert (root / "a/b/c.txt").read_bytes() == data and (root / "a/b/c.txt").stat().st_mtime == 1_700_000_000.0
    assert [p.name for p in (root / "a/b").iterdir()] == ["c.txt"]
    # the file there changed since it was listed: left alone
    got = sharesync.Receiving(root, "a/b/c.txt", sha, "an older hash", None)
    got.write(data)
    with pytest.raises(sharesync.SyncSkipped, match="changed here"):
        got.finish()
    # bytes that are not the ones announced
    got = sharesync.Receiving(root, "d.txt", sha, "", None)
    got.write(b"other")
    with pytest.raises(sharesync.SyncSkipped, match="changed while it was sent"):
        got.finish()
    assert not (root / "d.txt").exists() and not [p for p in root.iterdir() if p.name.endswith(".part")]
    # never through a link, never over a folder
    (tmp_path / "out").mkdir()
    (root / "lnk").symlink_to(tmp_path / "out")
    with pytest.raises(FileRefused, match="symbolic link"):
        sharesync.Receiving(root, "lnk/x.txt", sha, "", None)
    with pytest.raises(FileRefused, match="folder or a link"):
        sharesync.Receiving(root, "a/b", sha, "", None)
    # a conflict decided
    (root / "r.bat").write_text("mine")
    os.chmod(root / "r.bat", 0o755)
    (root / "r.bat.remote-20261213-101500").write_text("theirs")
    (root / "r.bat.remote-20261213-101501").write_text("theirs 2")
    assert sharesync.resolve(root, "r.bat.remote-20261213-101500", "remote") == "r.bat"
    assert (root / "r.bat").read_text() == "theirs" and (root / "r.bat").stat().st_mode & 0o777 == 0o755
    sharesync.resolve(root, "r.bat.remote-20261213-101501", "here")
    assert sorted(p.name for p in root.iterdir() if p.is_file()) == ["r.bat"]
    with pytest.raises(FileRefused, match="not the copy"):
        sharesync.resolve(root, "r.bat", "here")


def test_conflict_name():
    when = datetime.datetime(2026, 12, 13, 10, 15, 0)
    taken = {"a/x.bat.remote-20261213-101500"}
    assert sharesync.conflict_name("a/x.bat", when, taken.__contains__) == "a/x.bat.remote-20261213-101500-1"


# --- two OmniaCLIs: here syncs its space build with office (there) ---------


@pytest.fixture
async def pair(tmp_path):
    import httpx

    from omniacli.app import create_app
    from omniacli.auth import hash_token
    from omniacli.config import parse_settings

    from .conftest import USER_HASH, BasicAsSession

    def settings_of(name, auth_extra):
        conf = tmp_path / name
        conf.mkdir()
        return conf, parse_settings({"auth": {"users": {"admin": USER_HASH}, **auth_extra},
                                     "backup_dir": str(tmp_path / f"{name}-backups"),
                                     "jobs_dir": str(conf / "jobs"), "servers_file": "servers.yaml"}, base_dir=conf)
    _, there_settings = settings_of("there", {"links": {"office": {"token": hash_token("office-token"),
                                                                  "role": "admin"}}})
    conf, _ = settings_of("here", {})
    (conf / "links.yaml").write_text(yaml.safe_dump({"links": {"office": {"url": "http://there.test",
                                                                          "token": "office-token"}}}))
    here_settings = parse_settings({"auth": {"users": {"admin": USER_HASH}},
                                    "backup_dir": str(tmp_path / "here-backups"), "jobs_dir": str(conf / "jobs"),
                                    "servers_file": "servers.yaml"}, base_dir=conf)
    there_app = create_app(there_settings)
    here_app = create_app(here_settings, link_transport=httpx.ASGITransport(app=there_app))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(there_app)),
                                 base_url="http://there.test") as there, \
            httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(here_app)),
                              base_url="http://omniacli.test") as here:
        for client in (here, there):
            resp = await client.post("/api/vm-shares/save", headers=_h(client),
                                     json={"folder": str(tmp_path / f"{client.base_url.host}-shares")})
            assert resp.status_code == 200, resp.text
        resp = await here.post("/api/vm-shares/save", headers=_h(here),
                               json={"name": "build", "scope": "linked", "links": ["office"], "letter": "S"})
        assert resp.status_code == 200, resp.text
        here.root = tmp_path / "omniacli.test-shares" / "build"
        there.root = tmp_path / "there.test-shares" / "build"
        here.app, there.app = here_app, there_app
        yield here, there


def _h(client):
    return {**auth(), "Origin": str(client.base_url)}


async def _sync(here, path="", expect="success"):
    from .test_virtualmachines import _job
    resp = await here.post(f"/api/vm-shares/build/sync?path={path}", headers=_h(here))
    assert resp.status_code == 200, resp.text
    [job_id] = resp.json()["jobs"]
    data = await _job(here, job_id)
    assert data["status"] == expect, data
    return data


async def _status(here, path=""):
    resp = await here.get(f"/api/vm-shares/build/sync/status?path={path}", headers=_h(here))
    assert resp.status_code == 200, resp.text
    [link] = resp.json()["links"]
    assert link["name"] == "office" and not link["error"], link
    return link


async def test_a_space_synced_both_ways(pair, tmp_path):
    here, there = pair
    (here.root / "bin").mkdir()
    (here.root / "bin" / "build.bat").write_bytes(b"echo build\r\n")
    os.chmod(here.root / "bin" / "build.bat", 0o755)
    (tmp_path / "elsewhere").mkdir()
    (here.root / "elsewhere").symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere" / "private.txt").write_text("stays here")
    # before the first sync: there has no such space, everything goes
    status = await _status(here)
    assert status["status"] == {}
    assert (await _status(here, "bin"))["status"] == {"build.bat": "send"}
    data = await _sync(here)
    assert data["result"]["sync"] == {"link": "office", "sent": 1, "received": 0, "conflicts": []}
    assert (there.root / "bin" / "build.bat").read_bytes() == b"echo build\r\n"
    assert not (there.root / "elsewhere").exists()
    shares = (await there.get("/api/vm-shares", headers=_h(there))).json()["shares"]
    [made] = shares
    assert made["name"] == "build" and made["scope"] == "linked" and "letter" not in made
    assert made["synced_by"]["office"]["received"] == 1 and made["synced_by"]["office"]["user"] == "admin"
    logged = [e["detail"] for e in there.app.state.access_log.recent()]
    assert any("shared space build made for a sync" in d for d in logged)
    assert any("shared space build synced: 0 files sent from here, 1 received" in d for d in logged)
    assert any("shared space build: bin/build.bat received from a sync (12 bytes) for admin" in d for d in logged)
    assert not any("/sync/put" in d for d in logged)
    assert (await _status(here, "bin"))["status"] == {"build.bat": "same"}

    # a build there: its output comes here
    (there.root / "out").mkdir()
    (there.root / "out" / "setup.exe").write_bytes(b"MZ" * 1000)
    status = await _status(here)
    assert status["status"] == {"out": "receive"}
    assert {"name": "out", "kind": "dir", "size": 0, "modified": ""} in status["only_there"]
    assert (await _status(here, "out"))["status"] == {"setup.exe": "receive"}
    data = await _sync(here)
    assert data["result"]["sync"]["received"] == 1 and data["result"]["sync"]["sent"] == 0
    assert (here.root / "out" / "setup.exe").read_bytes() == b"MZ" * 1000
    assert (here.root / "out" / "setup.exe").stat().st_mtime == (there.root / "out" / "setup.exe").stat().st_mtime

    # changed on one side: that side's goes
    (there.root / "bin" / "build.bat").write_bytes(b"echo build 2\r\n")
    await _sync(here)
    assert (here.root / "bin" / "build.bat").read_bytes() == b"echo build 2\r\n"
    assert os.stat(here.root / "bin" / "build.bat").st_mode & 0o777 == 0o755  # kept its mode

    # changed on both: here wins, theirs comes as a copy (not sent back)
    (here.root / "bin" / "build.bat").write_bytes(b"echo mine\r\n")
    (there.root / "bin" / "build.bat").write_bytes(b"echo theirs\r\n")
    assert (await _status(here, "bin"))["status"] == {"build.bat": "conflict"}
    data = await _sync(here)
    [copy] = data["result"]["sync"]["conflicts"]
    assert copy.startswith("bin/build.bat.remote-")
    assert (here.root / copy).read_bytes() == b"echo theirs\r\n"
    assert (there.root / "bin" / "build.bat").read_bytes() == b"echo mine\r\n"
    assert sorted(p.name for p in (there.root / "bin").iterdir()) == ["build.bat"]
    # the copy taken: the next sync sends it
    resp = await here.post("/api/vm-shares/build/files/resolve", headers=_h(here),
                           json={"path": copy, "keep": "remote"})
    assert resp.status_code == 200 and resp.json()["path"] == "bin/build.bat"
    await _sync(here)
    assert (there.root / "bin" / "build.bat").read_bytes() == b"echo theirs\r\n"

    # nothing deleted: deleted here, it stays there and does not come back
    (here.root / "out" / "setup.exe").unlink()
    data = await _sync(here)
    assert data["result"]["sync"]["received"] == 0 and (there.root / "out" / "setup.exe").exists()
    assert not (here.root / "out" / "setup.exe").exists()
    assert (await _status(here, "out"))["status"] == {"setup.exe": "there"}
    (here.root / "out").rmdir()
    assert (await _status(here))["status"]["out"] == "there"
    # ...nor there: deleted there, it stays here
    (there.root / "bin" / "build.bat").unlink()
    data = await _sync(here)
    assert data["result"]["sync"]["sent"] == 0 and not (there.root / "bin" / "build.bat").exists()

    # one folder only
    (here.root / "bin" / "a.txt").write_text("a")
    (here.root / "b.txt").write_text("b")
    data = await _sync(here, "bin")
    assert data["result"]["sync"]["sent"] == 1 and not (there.root / "b.txt").exists()

    # the rows: the last sync, here and there
    [row] = (await here.get("/api/vm-shares", headers=_h(here))).json()["shares"]
    assert row["synced"]["office"]["under"] == "bin" and row["synced"]["office"]["sent"] == 1
    page = (await here.get("/objects/space/build", headers=_h(here))).text
    assert "both ways" in page and "1 sent, 0 received" in page and 'data-object-action="sync"' in page
    page = (await here.get("/vms/shares/build", headers=_h(here))).text
    assert 'data-sync="/api/vm-shares/build/sync"' in page and 'id="files-compare"' in page
    page = (await there.get("/objects/space/build", headers=_h(there))).text
    assert "by its own OmniaCLI" in page and 'data-object-action="sync"' not in page
    page = (await there.get("/vms/shares/build", headers=_h(there))).text
    assert "Synced by the link office" in page and "data-sync=" not in page


async def test_a_file_that_cannot_be_synced(pair):
    here, there = pair
    (here.root / "x").write_text("a file here")
    (here.root / "ok.txt").write_text("fine")
    (there.root).mkdir(parents=True, exist_ok=True)
    (there.root / "x").mkdir()
    (there.root / "x" / "inside.txt").write_text("a folder there")
    data = await _sync(here, expect="failed")
    # each way: the file x is not sent over the folder there, the folder's file does not come over x here
    assert data["error"] == ("2 files not synced: x: office: x: a folder or a link has that name here; "
                             "x/inside.txt: x/inside.txt: a folder of its path is a file here")
    assert (there.root / "ok.txt").read_text() == "fine"


async def test_sync_refused(pair):
    here, there = pair
    # a space not synced, a link it does not name
    await here.post("/api/vm-shares/save", headers=_h(here), json={"name": "mine", "scope": "local"})
    assert (await here.post("/api/vm-shares/mine/sync", headers=_h(here))).status_code == 400
    assert (await here.post("/api/vm-shares/build/sync?link=other", headers=_h(here))).status_code == 400
    # a file whose bytes are not the ones announced
    resp = await there.post("/api/vm-shares/build/sync/join", headers=_h(there))
    assert resp.json() == {"created": True, "machine": False}
    resp = await there.post("/api/vm-shares/build/sync/put?path=a.txt&sha256=00", headers=_h(there), content=b"x")
    assert resp.status_code == 409 and "changed while it was sent" in resp.json()["error"]
    resp = await there.post("/api/vm-shares/build/sync/put?path=../a.txt&sha256=00", headers=_h(there), content=b"x")
    assert resp.status_code == 400
    assert (await there.get("/api/vm-shares/build/sync/get?path=nope", headers=_h(there))).status_code == 404
    # a space that is local there is not written by a sync
    await there.post("/api/vm-shares/save", headers=_h(there), json={"original": "build", "name": "build",
                                                                     "scope": "local"})
    data = await _sync(here, expect="failed")
    assert data["error"] == ("office answered HTTP 409 to the shared space build: its shared space build is "
                             "local (its own machines only): set it synced on that OmniaCLI to sync it")
