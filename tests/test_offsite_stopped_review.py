# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The review of AD-016 slice 5 (b0922e3): a bigger copy under a backup's name never reaches the size the answer
says before its SHA-256 is checked; a machine whose list fails but whose /api/info answers has no rows «Machine ?»
(the list decides «stopped» as the download and REST do); a token limited to some servers never reaches a machine's
copies nor its destinations kept; what rclone says of a copy that cannot be read names the destination, never its
host, folder or settings."""

import hashlib
import json
import os
import sys

import httpx
import pytest

from omniacli import apiv1, destinations, offsitestopped, ops, pullcrypto
from omniacli.jobs import JobFailed

from .test_offsite_central import ADMIN, POST, pair  # noqa: F401 - the fixture
from .test_offsite_stopped import BACKUP, read_all, stopped  # noqa: F401 - the fixture

assert pair and stopped
CHUNK = 32_768


async def test_a_bigger_copy_under_the_name_never_reaches_the_size_said(stopped):  # noqa: F811
    # the backup its facts say: exactly five chunks; the copy under its name: another, bigger, with the same key
    said = os.urandom(5 * CHUNK)
    facts = {"size": len(said), "sha256": hashlib.sha256(said).hexdigest()}
    stopped.remote.put(stopped.found["sftp-a"], stopped.machine_id, content=os.urandom(300_000), facts_of=facts)
    # what leaves before it fails (the browser has a download whole once Content-Length bytes arrived)
    sent = 0
    with pytest.raises(offsitestopped.Refused, match="longer than its facts say"):
        async for piece in offsitestopped.decrypted(stopped.found["sftp-a"], "srv", "production", BACKUP, facts):
            sent += len(piece)
    assert sent < len(said)
    code, got, broken = await read_all(stopped, f"/offsite-copies/lab4/sftp-a/srv/production/{BACKUP}")
    assert broken and len(got) < len(said)
    assert "downloaded whole" not in json.dumps(stopped.app.state.access_log.recent())


async def test_a_machine_whose_list_fails_but_answers_has_no_rows_of_a_machine_stopped(stopped):  # noqa: F811
    stopped.machine.answer.clear()

    def refused():
        raise httpx.ConnectError("Connection refused")
    # its list fails, its /api/info answers: the download would say «it answers», so the list says so too
    stopped.machine.answer["/api/backups"] = refused
    data = (await stopped.get("/api/backups?link=lab4", headers=ADMIN)).json()
    assert data["error"] and not data.get("stopped") and "rows" not in data
    resp = await stopped.get(f"/offsite-copies/lab4/sftp-a/srv/production/{BACKUP}", headers=ADMIN)
    assert resp.status_code == 409 and "answers" in resp.json()["error"]
    # it answers nothing at all: its copies, and the download of one
    stopped.stop()
    data = (await stopped.get("/api/backups?link=lab4", headers=ADMIN)).json()
    assert data["stopped"] and data["count"] == 2
    code, got, broken = await read_all(stopped, data["rows"][0]["download"])
    assert code == 200 and not broken


async def test_a_token_limited_to_some_servers_never_reaches_a_machines_copies(stopped):  # noqa: F811
    made = await stopped.post("/api/access/tokens/save", headers=POST, json={"name": "boss", "role": "admin",
                                                                             "new": True})
    bearer = {"Authorization": f"Bearer {made.json()['token']}", "Accept": "application/json"}
    stopped.central.token_server_lists["boss"] = ("srv",)
    for path in ("/links/lab4/copies", "/links/lab4/destinations"):
        resp = await stopped.get(apiv1.PREFIX + path, headers=bearer)
        assert resp.status_code == 403 and "some servers only" in resp.json()["error"]["message"], path
    assert "listed in" not in json.dumps(stopped.app.state.access_log.recent())


FAKE = """#!{python}
import sys
if sys.argv[1] == "obscure":
    print("obscured")
    sys.exit(0)
sys.stderr.write("2026/11/30 ERROR : couldn't connect SSH: ssh: handshake failed to omniauser@10.9.8.7:22 "
                 "reading vault/kept/srv/production/x.zip.ocpf\\n")
sys.exit(3)
"""


@pytest.fixture
def rclone(tmp_path, monkeypatch):
    """A fake rclone that fails saying where the destination is (the real cat, not the conftest's)."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "rclone").write_text(FAKE.format(python=sys.executable))
    (bindir / "rclone").chmod(0o755)
    path = f"{bindir}:{os.environ.get('PATH', '')}"
    monkeypatch.setenv("PATH", path)
    monkeypatch.setattr(ops, "_ENV", {**ops._ENV, "PATH": path})


async def test_what_rclone_says_names_the_destination_never_where_it_is(rclone):
    dest = destinations.parse_destination("sftp-a", {
        "kind": "sftp", "path": "vault/kept", "settings": {"host": "10.9.8.7", "user": "omniauser",
                                                           "pass": "Never-Said-pw-1"}, "key": pullcrypto.new_key()})
    with pytest.raises(JobFailed) as found:
        async for _ in offsitestopped.cat(dest, "srv/production", "x.zip.ocpf"):
            pass
    text = str(found.value)
    assert "sftp-a" in text and "handshake failed" in text
    for word in ("10.9.8.7", "omniauser", "vault/kept", "Never-Said-pw-1"):
        assert word not in text
