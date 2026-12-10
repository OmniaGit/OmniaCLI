# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Browser sessions after the login form, and the limit on failed logins.

A session is a random token in an HttpOnly cookie; the server keeps only its
SHA-256, with the user, the end of its LIFETIME and a fingerprint of the
user's password hash: a changed password or a deleted user ends every
session of that user at once. The sessions are kept in a file (mode 600), so
that a restart of OmniaCLI does not log everybody out.

Failed logins are counted per address and per user name: the LIMIT-th
failure within WINDOW locks the login of that address and of that user name
for LOCK seconds. An address locked BAN_AFTER times within BAN_WINDOW is
banned: every request of it is refused until an admin unbans it (the Users
page, or omniacli unban-ip). The bans are kept in a file (mode 600); this
machine's own addresses (loopback) are never banned.
"""

from __future__ import annotations

import datetime
import hashlib
import ipaddress
import json
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

COOKIE = "omniacli_session"
LIFETIME = 8 * 3600  # seconds from the login, whatever is done meanwhile

LIMIT = 5  # failed logins within WINDOW that lock the login
WINDOW = 15 * 60
LOCK = 5 * 60  # seconds the login of an address or a user name stays locked
BAN_AFTER = 5  # locks of one address within BAN_WINDOW that ban it
BAN_WINDOW = 24 * 3600


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class SessionStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._sessions = {k: v for k, v in data.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass  # none yet, or unreadable: everybody logs in again

    def _save(self) -> None:
        """Write the live sessions; the caller holds the lock."""
        now = time.time()
        self._sessions = {k: v for k, v in self._sessions.items() if v.get("expires", 0) > now}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._sessions, fh)
            os.replace(tmp, self.path)
        except OSError:
            pass  # the sessions still work until a restart

    def create(self, user: str, password_hash: str) -> str:
        """A new session of user: the token for the cookie."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[_digest(token)] = {
                "user": user, "expires": time.time() + LIFETIME, "pw": _digest(password_hash)[:32],
            }
            self._save()
        return token

    def user(self, token: str | None, users: dict[str, str]) -> str | None:
        """The user of a live session: None when it ended, its password
        changed or the user is gone."""
        if not token:
            return None
        found = self._sessions.get(_digest(token))
        if found is None or found.get("expires", 0) <= time.time():
            return None
        current = users.get(found.get("user", ""))
        if current is None or not secrets.compare_digest(_digest(current)[:32], found.get("pw", "")):
            return None
        return found["user"]

    def drop(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            if self._sessions.pop(_digest(token), None) is not None:
                self._save()


class LoginLimiter:
    """The failed logins of the last WINDOW and the locks, per address and
    per user name; the locks of each address of the last BAN_WINDOW. Kept in
    memory: a restart of OmniaCLI forgets them (not the bans)."""

    def __init__(self):
        self._failures: dict[str, deque] = defaultdict(deque)
        self._locked_until: dict[str, float] = {}
        self._locks: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    @staticmethod
    def _keys(ip: str, user: str) -> tuple[str, str]:
        return f"ip:{ip}", f"user:{user.lower()}"

    def wait(self, ip: str, user: str) -> int:
        """Seconds before the next try is allowed; 0: allowed now."""
        now = time.time()
        with self._lock:
            left = max(self._locked_until.get(key, 0) - now for key in self._keys(ip, user))
        return max(0, int(left + 0.999))

    def failed(self, ip: str, user: str) -> bool:
        """Count a failure; True when it locked the address for the
        BAN_AFTER-th time within BAN_WINDOW: the caller bans it."""
        now = time.time()
        ban = False
        with self._lock:
            for key in self._keys(ip, user):
                times = self._failures[key]
                while times and now - times[0] > WINDOW:
                    times.popleft()
                times.append(now)
                if len(times) < LIMIT:
                    continue
                times.clear()
                self._locked_until[key] = now + LOCK
                if key.startswith("ip:") and ip:
                    locks = self._locks[ip]
                    while locks and now - locks[0] > BAN_WINDOW:
                        locks.popleft()
                    locks.append(now)
                    if len(locks) >= BAN_AFTER:
                        locks.clear()
                        ban = True
        return ban

    def succeeded(self, ip: str, user: str) -> None:
        with self._lock:
            for key in self._keys(ip, user):
                self._failures.pop(key, None)
            self._locks.pop(ip, None)


def bannable(ip: str) -> bool:
    """False for this machine's own addresses (a proxy in front of OmniaCLI
    that passed no client address would show every client as one) and for
    what is no address."""
    try:
        return not ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


class BanList:
    """The banned addresses, in a file (mode 600): {address: {since, user,
    detail}}. Read again when the file changes, so omniacli unban-ip works on
    a running OmniaCLI."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._bans: dict[str, dict] = {}
        self._stamp = None
        self._reload()

    def _reload(self) -> None:
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None
        if stamp == self._stamp:
            return
        self._stamp = stamp
        try:
            data = json.loads(self.path.read_text(encoding="utf-8")) if stamp else {}
        except (OSError, ValueError):
            return  # unreadable now: the bans read before stay
        self._bans = {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self._bans, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.path)
        st = self.path.stat()
        self._stamp = (st.st_mtime_ns, st.st_size)

    def banned(self, ip: str) -> bool:
        if not ip:
            return False
        with self._lock:
            self._reload()
            return ip in self._bans

    def ban(self, ip: str, user: str = "", detail: str = "") -> bool:
        """True when ip is banned now (False: never banned, or already)."""
        if not bannable(ip):
            return False
        with self._lock:
            self._reload()
            if ip in self._bans:
                return False
            self._bans[ip] = {"since": datetime.datetime.now().isoformat(timespec="seconds"),
                              "user": user[:64], "detail": detail[:200]}
            self._save()
        return True

    def unban(self, ip: str) -> bool:
        """True when ip was banned."""
        with self._lock:
            self._reload()
            if self._bans.pop(ip, None) is None:
                return False
            self._save()
        return True

    def all(self) -> dict[str, dict]:
        with self._lock:
            self._reload()
            return dict(sorted(self._bans.items(), key=lambda item: item[1].get("since", ""), reverse=True))
