# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Failed logins: 5 in a row lock the login of the address and of the user
name for 5 minutes; an address locked 5 times within a day is banned, every
request of it refused, until an admin unbans it."""

import json
import time
from urllib.parse import urlencode

import httpx
import pytest

from omniacli import cli, sessions
from omniacli.sessions import BAN_AFTER, LIMIT, LOCK, BanList, LoginLimiter

from .conftest import PASSWORD
from .test_app import AUTH, HOST, client  # noqa: F401

ATTACKER = "203.0.113.7"
ORIGIN = {"Origin": f"http://{HOST}"}


@pytest.fixture
def clock(monkeypatch):
    """time.time moved forward by hand."""
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


def test_five_failures_lock_for_five_minutes(clock):
    limiter = LoginLimiter()
    for _ in range(LIMIT - 1):
        assert limiter.failed("198.51.100.1", "anna") is False
    assert limiter.wait("198.51.100.1", "anna") == 0
    limiter.failed("198.51.100.1", "anna")
    assert limiter.wait("198.51.100.1", "anna") == LOCK
    # the address for every user name, the user name from every address
    assert limiter.wait("198.51.100.1", "luca") == LOCK and limiter.wait("198.51.100.2", "Anna") == LOCK
    clock[0] += LOCK - 1
    assert limiter.wait("198.51.100.1", "anna") == 1
    clock[0] += 1
    assert limiter.wait("198.51.100.1", "anna") == 0
    # the lock started the count again: one failure locks nothing
    limiter.failed("198.51.100.1", "anna")
    assert limiter.wait("198.51.100.1", "anna") == 0


def test_the_fifth_lock_of_an_address_bans_it(clock):
    limiter = LoginLimiter()
    for lock in range(1, BAN_AFTER + 1):
        results = [limiter.failed(ATTACKER, f"user{lock}") for _ in range(LIMIT)]
        assert results == [False] * (LIMIT - 1) + [lock == BAN_AFTER]
        clock[0] += LOCK
    # a good login forgets the locks of the address
    for _ in range(BAN_AFTER - 1):
        for _ in range(LIMIT):
            limiter.failed(ATTACKER, "x")
        clock[0] += LOCK
    limiter.succeeded(ATTACKER, "x")
    assert [limiter.failed(ATTACKER, "x") for _ in range(LIMIT)][-1] is False
    # locks older than a day do not count
    other = "198.51.100.9"
    for _ in range(BAN_AFTER - 1):
        for _ in range(LIMIT):
            limiter.failed(other, "y")
        clock[0] += LOCK
    clock[0] += sessions.BAN_WINDOW
    assert [limiter.failed(other, "y") for _ in range(LIMIT)][-1] is False


def test_the_ban_list(tmp_path):
    path = tmp_path / "banned_ips.json"
    bans = BanList(path)
    assert bans.ban(ATTACKER, "admin", "test") and not bans.ban(ATTACKER)
    # never this machine's own addresses, nor what is no address
    assert not bans.ban("127.0.0.1") and not bans.ban("::1") and not bans.ban("") and not bans.ban("x")
    assert path.stat().st_mode & 0o777 == 0o600
    # kept, and read again when another process changes the file
    again = BanList(path)
    assert again.banned(ATTACKER) and again.all()[ATTACKER]["user"] == "admin"
    assert BanList(path).unban(ATTACKER)
    assert not bans.banned(ATTACKER) and not bans.unban(ATTACKER)


def test_unban_ip_command(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda path: env["settings"])
    path = env["settings"].jobs_dir.parent / "banned_ips.json"
    BanList(path).ban(ATTACKER, "admin")
    assert cli.main(["unban-ip"]) == 0 and ATTACKER in capsys.readouterr().out
    assert cli.main(["unban-ip", ATTACKER]) == 0
    assert not BanList(path).banned(ATTACKER)
    assert cli.main(["unban-ip", ATTACKER]) == 1


async def _login(c, user, password):
    return await c.post("/login", headers={**ORIGIN, "Content-Type": "application/x-www-form-urlencoded"},
                        content=urlencode({"username": user, "password": password, "next": "/"}))


async def test_an_address_banned_until_an_admin_unbans_it(client, clock):
    app = client.app
    transport = httpx.ASGITransport(app=app, client=(ATTACKER, 4321))
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{HOST}") as attacker:
        for lock in range(1, BAN_AFTER + 1):
            for attempt in range(1, LIMIT + 1):
                resp = await _login(attacker, f"user{lock}", "wrong")
                if lock == BAN_AFTER and attempt == LIMIT:
                    assert resp.status_code == 403 and "banned" in resp.text
                elif attempt == LIMIT:
                    assert resp.status_code == 401 and "try again in 300 seconds" in resp.text
                else:
                    assert resp.status_code == 401
            if lock < BAN_AFTER:
                # locked: the right password waits too
                assert (await _login(attacker, "admin", PASSWORD)).status_code == 429
            clock[0] += LOCK
        # everything refused now, the right password and the login page too
        for resp in (await _login(attacker, "admin", PASSWORD), await attacker.get("/login"),
                     await attacker.get("/api/jobs", headers={"Authorization": AUTH})):
            assert resp.status_code == 403 and "banned" in resp.text
        saved = json.loads((app.state.bans.path).read_text())
        assert list(saved) == [ATTACKER] and saved[ATTACKER]["user"] == f"user{BAN_AFTER}"
        # the admins see it on the Users page and unban it (from another address)
        page = await client.get("/users", headers={"Authorization": AUTH})
        assert page.status_code == 200 and ATTACKER in page.text
        resp = await client.post("/api/access/banned/unban", headers={"Authorization": AUTH, **ORIGIN},
                                 json={"ip": ATTACKER})
        assert resp.status_code == 200, resp.text
        assert (await _login(attacker, "admin", PASSWORD)).status_code == 303
        resp = await client.post("/api/access/banned/unban", headers={"Authorization": AUTH, **ORIGIN},
                                 json={"ip": ATTACKER})
        assert resp.status_code == 400 and "not banned" in resp.text


async def test_this_machine_is_never_banned(client, clock):
    # the test client is 127.0.0.1, as every client is behind a proxy that passes no address
    for _ in range(BAN_AFTER):
        for _ in range(LIMIT):
            await _login(client, "nobody", "wrong")
        clock[0] += LOCK
    assert client.app.state.bans.all() == {}
    assert (await _login(client, "admin", PASSWORD)).status_code == 303


async def test_a_banned_address_gets_no_websocket(client):
    app = client.app
    app.state.bans.ban(ATTACKER, "x")
    sent = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "websocket", "path": "/servers/srv/test/shell/ws", "raw_path": b"/servers/srv/test/shell/ws",
             "query_string": b"", "headers": [(b"host", HOST.encode())], "client": (ATTACKER, 1),
             "server": (HOST, 80), "scheme": "ws", "subprotocols": [], "asgi": {"version": "3.0"},
             "root_path": ""}
    await app(scope, receive, send)
    assert sent == [{"type": "websocket.close", "code": 1008}]
