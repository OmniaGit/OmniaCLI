# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 5, «Una macchina ferma» (§16.5): when a linked machine whose destinations are kept here does not
answer, the central panel lists those destinations itself (nothing kept) and its Backups page has a row per copy with
its facts, «Machine ?», the pills of the destinations, Download and no Delete; the download is decrypted while it
arrives, nothing on the central's disk, its SHA-256 the facts'; a copy cut short, changed, of another machine or
without facts never gives a whole file; the key superseded of the same place opens a copy made before; this panel's
admins only, every use of the credentials kept in the access log with on_behalf; REST and MCP together; no secret by
value in an answer or a log."""

import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path

import httpx
import pytest

from omniacli import apiv1, destinations, offsite, offsitefacts, offsitestopped, pullcrypto
from omniacli.jobs import JobFailed

from .test_mcp import HEADERS as MCP_HEADERS, call
from .test_offsite_central import ADMIN, POST, _dest, pair, switch  # noqa: F401 - the fixture

assert pair
BACKUP = "scheduled_srv_20261129_020000.zip"
OLDER = "pre-update_srv_20261120_101500.zip"
HEADER = pullcrypto._HEADER.size
DEV = {"Authorization": "Basic ZGV2OnNlY3JldA==", "Accept": "application/json"}


class Remote:
    """The destinations as rclone would read them: tmp/<path>/<folder>/<file>."""

    def __init__(self, root: Path):
        self.root = root
        self.listed: list[str] = []

    def file(self, dest, folder, name) -> Path:
        return self.root / dest.path / folder / name

    async def list_all(self, dest):
        self.listed.append(dest.name)
        base = self.root / dest.path
        files: dict = {}
        for path in base.rglob("*") if base.is_dir() else ():
            if path.is_file():
                folder = "" if path.parent == base else str(path.parent.relative_to(base))
                files.setdefault(folder, {})[path.name] = (path.stat().st_size, "2026-11-29T02:10:00Z")
        return files

    async def cat(self, dest, folder, name):
        path = self.file(dest, folder, name)
        if not path.is_file():
            raise JobFailed(f"rclone cat on {dest.name}: object not found")
        data = path.read_bytes()
        for at in range(0, len(data), 7000):
            await asyncio.sleep(0)
            yield data[at:at + 7000]

    def put(self, dest, machine, file=BACKUP, content=None, key=None, folder="srv/production", facts=True,
            facts_of=None) -> bytes:
        """A copy of a backup made by machine in dest, with its facts (encrypted with key, the destination's by
        default); the backup's bytes."""
        content = content if content is not None else os.urandom(150_000)
        key = pullcrypto.parse_key(key or dest.key)
        target = self.file(dest, folder, file + destinations.SUFFIX)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / file
            plain.write_bytes(content)
            pullcrypto.encrypt_file(key, destinations.CONTEXT, plain, target, chunk=32_768)
            if facts:
                server, _, role = folder.rpartition("/")
                said = {"format": 1, "machine": machine, "server": server, "role": role, "workspace": "acme",
                        "kind": "automatic", "file": file, "time": "2026-11-29T02:00:00",
                        "sha256": hashlib.sha256(content).hexdigest(), "size": len(content),
                        **(facts_of or {})}
                (Path(tmp) / "f.json").write_text(json.dumps(said))
                pullcrypto.encrypt_file(key, offsitefacts.CONTEXT, Path(tmp) / "f.json",
                                        target.with_name(target.name + offsitefacts.FACTS))
        return content


@pytest.fixture
async def stopped(pair, tmp_path, monkeypatch):  # noqa: F811 - the fixture imported
    """lab4's destinations kept on the central panel, a copy of srv/production in sftp-a and in sftp-ws, then lab4
    stopped (its link refuses every connection)."""
    remote = Remote(tmp_path / "remote")
    monkeypatch.setattr(offsite, "list_all", remote.list_all)
    monkeypatch.setattr(offsitestopped, "cat", remote.cat)
    assert (await switch(pair, True)).status_code == 200
    kept = json.loads(pair.file.read_text())
    found = destinations.load_destinations(pair.m.destinations_file)
    pair.remote, pair.machine_id, pair.found = remote, kept["machine"], found
    pair.content = remote.put(found["sftp-a"], kept["machine"])
    remote.put(found["sftp-ws"], kept["machine"], content=pair.content)
    pair.older = remote.put(found["sftp-a"], kept["machine"], file=OLDER)
    # not rows: a copy without facts (an upload interrupted), one of a folder that is no instance of lab4
    remote.put(found["sftp-a"], kept["machine"], file="manual_srv_20261128_120000.zip", facts=False)
    remote.put(found["sftp-a"], kept["machine"], folder="other/production")

    def refused():
        raise httpx.ConnectError("Connection refused")
    pair.stop = lambda: pair.machine.answer.update({p: refused for p in ("/api/backups", "/api/info")})
    pair.stop()
    yield pair


def log_of(pair) -> str:
    return json.dumps(pair.app.state.access_log.recent())


async def test_a_machine_stopped_has_its_copies_as_rows(stopped):
    resp = await stopped.get("/api/backups?link=lab4", headers=ADMIN)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["stopped"] and "Connection refused" in data["error"] and data["count"] == 2
    assert {d["destination"]: d["state"] for d in data["destinations"]} == {"sftp-a": "ready", "sftp-ws": "ready"}
    rows = {r["file"]: r for r in data["rows"]}
    assert set(rows) == {BACKUP, OLDER}
    row = rows[BACKUP]
    # one row per backup, with «Machine ?» and the pills of both destinations; Download from here, no Delete
    assert row["places"]["machine"] == {"present": None}
    assert [p["destination"] for p in row["places"]["offsite"]] == ["sftp-a", "sftp-ws"]
    assert row["download"] == f"/offsite-copies/lab4/sftp-a/srv/production/{BACKUP}"
    assert not row["can_delete"] and not row["can_stage"] and not row["can_instance"] and row["kind"] == "scheduled"
    assert rows[OLDER]["kind"] == "pre-update" and [p["destination"] for p in rows[OLDER]["places"]["offsite"]] == \
        ["sftp-a"]
    # every opening reads the destinations again (nothing kept), each once
    before = len(stopped.remote.listed)
    await stopped.get("/api/backups?link=lab4", headers=ADMIN)
    assert sorted(stopped.remote.listed[before:]) == ["sftp-a", "sftp-ws"]
    # the use of the credentials kept, in the access log with who it was for
    entries = [e for e in stopped.app.state.access_log.recent() if "listed in sftp-a, sftp-ws" in e.get("detail", "")]
    assert entries and entries[-1]["on_behalf"] == "admin" and entries[-1]["server"] == "lab4"
    for text in (resp.text, log_of(stopped)):
        assert not any(s in text for s in stopped.secrets)
        assert "vault/" not in text and "172.30.0.9" not in text
    # a developer of this panel: the machine does not answer, and that is all
    dev = (await stopped.get("/api/backups?link=lab4", headers=DEV)).json()
    assert dev["error"] and "rows" not in dev and "stopped" not in dev


async def test_without_the_switch_no_rows_and_the_remedy_said(stopped):
    assert (await switch(stopped, False)).status_code == 200
    data = (await stopped.get("/api/backups?link=lab4", headers=ADMIN)).json()
    assert data["error"] and data.get("not_kept") and "rows" not in data
    assert "listed in" not in log_of(stopped).split("no more kept")[-1]


async def test_the_download_is_decrypted_while_it_arrives_and_nothing_stays(stopped):
    central = stopped.central.jobs_dir.parent
    before = sorted(p for p in central.rglob("*") if p.is_file())
    temp_before = set(os.listdir(tempfile.gettempdir()))
    url = f"/offsite-copies/lab4/sftp-a/srv/production/{BACKUP}"
    async with stopped.stream("GET", url, headers=ADMIN) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-length"] == str(len(stopped.content))
        assert resp.headers["cache-control"] == "no-store" and BACKUP in resp.headers["content-disposition"]
        got = b"".join([piece async for piece in resp.aiter_bytes()])
    assert hashlib.sha256(got).hexdigest() == hashlib.sha256(stopped.content).hexdigest()
    # nothing written on the central's disk but its access log
    after = sorted(p for p in central.rglob("*") if p.is_file())
    assert [p for p in after if p not in before and "access" not in p.name] == []
    assert not {n for n in set(os.listdir(tempfile.gettempdir())) - temp_before if n.startswith("omniacli-")}
    log = log_of(stopped)
    assert f"{BACKUP} from sftp-a, decrypted here while it arrives" in log
    assert "downloaded whole, its SHA-256 the one of its facts" in log
    assert '"on_behalf": "admin"' in log and not any(s in log for s in stopped.secrets)
    # a developer never; and when the machine answers, its own row downloads it
    assert (await stopped.get(url, headers=DEV)).status_code == 403
    stopped.machine.answer.clear()
    resp = await stopped.get(url, headers=ADMIN)
    assert resp.status_code == 409 and "answers" in resp.json()["error"]


async def read_all(pair, url) -> tuple[int, bytes, bool]:
    """(status, bytes received, whether the answer ended before its end). httpx's ASGI transport hands the answer over
    once the app ended: an answer broken has no status here (None); a browser has the status and a download failed."""
    got, broken, code = b"", False, None
    try:
        async with pair.stream("GET", url, headers=ADMIN) as resp:
            code = resp.status_code
            async for piece in resp.aiter_bytes():
                got += piece
    except Exception:  # noqa: BLE001 - the connection ended before the end, as a browser sees it
        broken = True
    return code, got, broken


async def test_a_copy_cut_short_or_changed_never_gives_a_whole_file(stopped):
    copy = stopped.remote.file(stopped.found["sftp-a"], "srv/production", BACKUP + destinations.SUFFIX)
    whole = copy.read_bytes()
    url = f"/offsite-copies/lab4/sftp-a/srv/production/{BACKUP}"
    for damaged in (whole[:-5000],                      # cut in its last chunk
                    whole[:len(whole) - ((len(whole) - HEADER) % 32_784 or 32_784)],  # cut at a chunk's end
                    whole[:-1] + bytes([whole[-1] ^ 1])):  # a byte changed
        copy.write_bytes(damaged)
        code, got, broken = await read_all(stopped, url)
        assert code in (200, None) and broken and len(got) < len(stopped.content)
    assert log_of(stopped).count("ended before its end") == 3
    # its facts say another size or SHA-256 (the copy whole): the last chunk is held back, the download fails
    copy.write_bytes(whole)
    stopped.remote.put(stopped.found["sftp-a"], stopped.machine_id, content=stopped.content,
                       facts_of={"sha256": "0" * 64})
    code, got, broken = await read_all(stopped, url)
    assert broken and len(got) < len(stopped.content)


async def test_a_copy_of_another_machine_or_without_facts_is_refused(stopped):
    stopped.remote.put(stopped.found["sftp-a"], "f" * 32, file=BACKUP)
    resp = await stopped.get(f"/offsite-copies/lab4/sftp-a/srv/production/{BACKUP}", headers=ADMIN)
    assert resp.status_code == 409 and "another machine" in resp.json()["error"]
    resp = await stopped.get("/offsite-copies/lab4/sftp-a/srv/production/manual_srv_20261128_120000.zip",
                             headers=ADMIN)
    assert resp.status_code == 409 and "no facts" in resp.json()["error"]
    resp = await stopped.get(f"/offsite-copies/lab4/sftp-a/other/production/{BACKUP}", headers=ADMIN)
    assert resp.status_code == 409 and "not an instance" in resp.json()["error"]
    resp = await stopped.get(f"/offsite-copies/lab4/nowhere/srv/production/{BACKUP}", headers=ADMIN)
    assert resp.status_code == 409


async def test_a_copy_made_with_a_superseded_key_opens_with_it(stopped):
    # sftp-a made again on lab4 with another key (same place), read by the central while lab4 answers
    stopped.machine.answer.clear()
    old_key = stopped.found["sftp-a"].key
    found = destinations.load_destinations(stopped.m.destinations_file)
    found["sftp-a"] = _dest("sftp-a", found["sftp-a"].settings["pass"])
    destinations.save_destinations(stopped.m.destinations_file, found)
    await stopped.app.state.offsite_refresh("lab4", "admin", "test", force=True)
    kept = json.loads(stopped.file.read_text())
    assert kept["destinations"]["sftp-a"]["key"] != old_key and \
        any(s["key"] == old_key for s in kept["superseded"])
    stopped.stop()
    code, got, broken = await read_all(stopped, f"/offsite-copies/lab4/sftp-a/srv/production/{BACKUP}")
    assert code == 200 and not broken and got == stopped.content


async def test_the_rest_api_and_mcp_say_the_same_rows(stopped):
    made = await stopped.post("/api/access/tokens/save", headers=POST, json={"name": "boss", "role": "admin",
                                                                             "new": True})
    bearer = {"Authorization": f"Bearer {made.json()['token']}", "Accept": "application/json"}
    v1 = apiv1.PREFIX + "/links/lab4/copies"
    rest = (await stopped.get(v1, headers=bearer)).json()
    assert rest["answers"] is False and rest["count"] == 2
    mcp = await call(stopped, "link_offsite_copies", headers={**MCP_HEADERS, **bearer}, link="lab4")
    assert mcp.get("count") == 2, mcp
    assert [r["file"] for r in mcp["rows"]] == [r["file"] for r in rest["rows"]]
    for text in (json.dumps(rest), json.dumps(mcp)):
        assert not any(s in text for s in stopped.secrets) and "vault/" not in text
    stopped.machine.answer.clear()
    assert (await stopped.get(v1, headers=bearer)).json() == {"link": "lab4", "answers": True}


async def test_a_machine_that_hangs_has_its_rows_within_seven_seconds(stopped, monkeypatch):
    stopped.machine.answer.clear()
    asgi = stopped.machine.asgi

    class Hanging:
        async def handle_async_request(self, request):
            # a machine that hangs: its list and its /api/info (the review of b0922e3: the list decides «stopped» by
            # /api/info too, as the download)
            if request.url.path in ("/api/backups", "/api/info"):
                await asyncio.sleep(30)
            return await asgi.handle_async_request(request)
    stopped.machine.asgi = Hanging()
    loop = asyncio.get_running_loop()
    start = loop.time()
    data = (await stopped.get("/api/backups?link=lab4", headers=ADMIN)).json()
    took = loop.time() - start
    assert data["stopped"] and data["count"] == 2 and took < 7


def test_the_stream_decryptor_is_decrypt_file(tmp_path):
    key = pullcrypto.parse_key(pullcrypto.new_key())
    for size in (0, 1, 4096, 4096 * 3, 4096 * 3 + 17):
        plain, sealed, back = tmp_path / "p", tmp_path / "s", tmp_path / "b"
        plain.write_bytes(os.urandom(size))
        pullcrypto.encrypt_file(key, "ctx", plain, sealed, chunk=4096)
        data = sealed.read_bytes()
        opener = pullcrypto.StreamDecryptor(key, "ctx")
        got = b"".join(opener.feed(data[i:i + 1000]) for i in range(0, len(data), 1000)) + opener.finish()
        pullcrypto.decrypt_file(key, "ctx", sealed, back)
        assert got == back.read_bytes() == plain.read_bytes()
        # cut short anywhere, a wrong key or another context: never the whole file
        for bad in (data[:-1], data[:HEADER + 4112] if size > 4096 else data[:HEADER + 5]):
            opener = pullcrypto.StreamDecryptor(key, "ctx")
            with pytest.raises(pullcrypto.PullerCryptoError):
                opener.feed(bad)
                opener.finish()
        with pytest.raises(pullcrypto.PullerCryptoError):
            pullcrypto.decrypt_bytes(key, "other", data)
