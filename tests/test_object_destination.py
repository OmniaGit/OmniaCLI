# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Destination as an object (omniacli/objects/destination): its password
never shown, files of a space published on a real https server."""
import stat
from pathlib import Path

import yaml

from omniacli import uploads

from .test_app import client, wait_job  # noqa: F401 (the client fixture)
from .test_object_space import as_user, folder, make, texts
from .test_uploads import HOST_KEY, Site, site  # noqa: F401 (the site fixture)

ADMIN = as_user("admin")


async def save(client, name="dl", original="", expect=200, **data):  # noqa: F811
    resp = await client.post("/api/objects/destination/save", headers=ADMIN,
                             json={"original": original, "name": name, "data": data})
    assert resp.status_code == expect, resp.text
    return resp.json().get("error", "")


async def ask(client, action, what="run", **values):  # noqa: F811
    resp = await client.post(f"/api/objects/destination/dl/{action}/{what}", headers=ADMIN, json={"values": values})
    data = resp.json()
    return await wait_job(client, data["job"]) if "job" in data else {**data, "code": resp.status_code}


def https(port=None, **more):
    return {"protocol": "https", "host": "localhost", "port": str(port or ""), "username": "up", "password": "pw!x",
            "channels": [{"channel": "candidate", "path": "/upload",
                          "download": f"https://localhost:{port}/download" if port else ""}], **more}


async def test_the_password_is_kept_and_never_shown(env, client):  # noqa: F811
    file = env["settings"].uploads_file
    assert "a password is needed" in await save(client, expect=400, **https(password=""))
    await save(client, label="The download site", **https())
    assert "The download site" in (await client.get("/objects/destination", headers=ADMIN)).text
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    for path in ("/objects/destination", "/objects/destination/dl", "/api/objects/destination"):
        text = (await client.get(path, headers=ADMIN)).text
        assert "localhost" in text and "pw!x" not in text and "kept\\u" not in text
        # the admins' only, as where a recipe uploads
        shown = await client.get(path, headers=as_user("dev"))
        assert shown.status_code == 404 or "localhost" not in shown.text
    # changed with the password left empty: the one kept, under a new name too
    await save(client, "dl2", "dl", **https(password="", username="other"))
    assert uploads.load(file)["dl2"].password == "pw!x" and "dl" not in uploads.load(file)
    # never sent to another server
    assert "a password is needed" in await save(client, "dl2", "dl2", expect=400, **https(password="", host="evil.org"))
    assert "given twice" in await save(client, "x", expect=400, **https(channels=[
        {"channel": "a", "path": "/a"}, {"channel": "a", "path": "/b"}]))
    # with a key: no password is asked, nor kept
    await save(client, "dl2", "dl2", protocol="sftp", host="frs.example.com", username="me", key="/srv/id",
               host_key=HOST_KEY, channels=[{"channel": "c", "path": "/home/c"}])
    assert "password" not in yaml.safe_load(file.read_text())["destinations"]["dl2"]
    assert (await client.post("/api/objects/destination/dl2/delete", headers=ADMIN)).status_code == 200
    assert uploads.load(file) == {}


async def test_the_form_reads_the_host_key(client, monkeypatch):  # noqa: F811
    async def scan(host, port=None):
        assert (host, port) == ("frs.example.com", 2222)
        return [{"line": HOST_KEY, "type": "ssh-ed25519", "fingerprint": "SHA256:abc"}]
    monkeypatch.setattr(uploads, "scan_host_key", scan)
    asked = {"data": {"host": " frs.example.com ", "port": "2222"}}
    url = "/api/objects/destination/form/"
    done = await client.post(url + "scan", headers=ADMIN, json=asked)
    assert done.json() == {"fill": {"host_key": HOST_KEY}, "notes": ["ssh-ed25519 SHA256:abc"]}
    assert (await client.post(url + "scan", headers=as_user("dev"), json=asked)).status_code == 403
    assert (await client.post(url + "other", headers=ADMIN, json=asked)).status_code == 404


async def test_files_of_a_space_published(env, client, site):  # noqa: F811
    await save(client, **https(site, password="pw"))
    await make(client, "out")
    root = folder(env) / "out"
    (root / "win").mkdir()
    (root / "win" / "setup.exe").write_bytes(b"new one")
    (root / "notes.txt").write_text("notes")
    (root / "a b.txt").write_text("x")
    asked = {"channel": "candidate", "files": "out/win/setup.exe, out/notes.txt"}
    for bad, why in (({"files": "out/none.exe"}, "No file none.exe"), ({"files": "nope/x"}, "No shared space nope"),
                     ({"files": "out/../../x"}, "out/../../x"), ({"files": "out/a b.txt"}, "cannot be published"),
                     ({"name": "one.exe"}, "one file only"),
                     ({"files": "out/notes.txt,out/notes.txt"}, "Two files would be notes.txt")):
        done = await ask(client, "publish", "simulate", **{**asked, **bad})
        assert not done["possible"] and why in texts(done), done
    done = await ask(client, "publish", "simulate", **asked)
    assert done["possible"] and "is replaced" not in texts(done) and Site.files == {}
    job = await ask(client, "publish", **asked)
    base = f"https://localhost:{site}/download"
    assert job["status"] == "success", job
    assert job["result"]["outputs"]["addresses"] == [f"{base}/setup.exe", f"{base}/notes.txt"]
    assert Site.files == {"setup.exe": b"new one", "notes.txt": b"notes"}
    done = await ask(client, "publish", "simulate", **asked)
    assert f"{base}/setup.exe serves a file of 7 bytes now: it is replaced" in texts(done)
    job = await ask(client, "publish", channel="candidate", files="out/notes.txt", name="read.txt")
    assert job["status"] == "success" and Site.files["read.txt"] == b"notes"
    job = await ask(client, "check", channel="candidate", name="setup.exe")
    assert job["status"] == "success" and job["result"]["outputs"]["address"] == f"{base}/setup.exe"
    assert (await ask(client, "check", channel="candidate", name="gone.exe"))["status"] == "failed"
    # over https the server tells no list
    assert (await ask(client, "list", channel="candidate"))["code"] == 404


async def test_a_channel_is_listed(env, client, monkeypatch):  # noqa: F811
    asked = []

    async def capture(cmd, input=None, timeout=None):
        asked.append((cmd, input))
        return 0, 'sftp> ls -l "/home/c/"\n-rw-r--r-- 1 me me 7 Dec 21 10:00 /home/c/setup.exe\n'
    monkeypatch.setattr(uploads, "capture", capture)
    await save(client, protocol="sftp", host="frs.example.com", username="me", key="/srv/id", host_key=HOST_KEY,
               channels=[{"channel": "c", "path": "/home/c"}])
    job = await ask(client, "list", channel="c")
    assert job["status"] == "success", job
    assert job["result"]["outputs"]["listing"] == ["-rw-r--r-- 1 me me 7 Dec 21 10:00 /home/c/setup.exe"]
    cmd, given = asked[0]
    assert cmd[0] == "sftp" and cmd[-1] == "me@frs.example.com" and given == b'ls -l "/home/c/"\n'
    dest = uploads.check("f", {"protocol": "ftps", "host": "h.org", "username": "u", "password": "secret",
                               "channels": {"root": "/", "r": "/www/r"}})
    cmd, given = uploads.list_command(dest, "r", Path("/none"))
    assert cmd[-1] == "ftp://h.org/www/r/" and "--ssl-reqd" in cmd and not any("secret" in c for c in cmd)
    assert uploads.list_command(dest, "root")[0][-1] == "ftp://h.org/" and b"secret" in given
