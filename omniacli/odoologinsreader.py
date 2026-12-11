# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The logins of Odoo's users read from the log of every live instance
every 5 minutes, into their archive (odoologins.py).

A stand-in: the branch of the instances' monitor reads them in its own
reading of the logs (instancelog.InstanceLog through odoolog.Counter), and
this module goes when the two branches are merged. Here the log is read as
the Log page reads it: a log file from the position and inode of the last
read (logtail.read_since), a compose instance's through docker compose logs
from the time of its last line (ops.compose_log). The first read takes the
last lines the Log page shows first. Where the reading is: cursor.json in
the instance's folder of the archive (600).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time

from . import odoolog, ops
from .logtail import read_since

_logger = logging.getLogger(__name__)

EVERY = 300  # seconds between two rounds
MORE_READS = 20  # reads of a file in one round, while it has more
CURSOR = "cursor.json"


class LoginsReader:
    def __init__(self, settings, archive):
        self.settings, self.archive = settings, archive
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    def instances(self) -> list:
        return [inst for srv in self.settings.servers.values() if srv.active
                for inst in srv.instances.values() if inst.plugin is not None]

    def covers(self, instance) -> bool:
        """Whether its logins are read: an instance of a live server, with a log file or a compose project."""
        srv = self.settings.servers.get(instance.server)
        return bool(srv is not None and srv.active and instance.plugin is not None
                    and (instance.log_file is not None or instance.restart.type == "compose"))

    def _cursor_path(self, key: str):
        return self.archive.folder(key) / CURSOR

    def load_cursor(self, key: str) -> dict:
        try:
            found = json.loads(self._cursor_path(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def save_cursor(self, key: str, cursor: dict) -> None:
        path = self._cursor_path(key)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(cursor, out)
        os.replace(tmp, path)

    async def read(self, instance, now: float | None = None) -> int:
        """Read the new lines of the instance's log and keep its logins; the logins kept."""
        key = instance.key
        cursor = self.load_cursor(key)
        kept = 0
        for _ in range(MORE_READS):
            if instance.log_file is None:
                found = await ops.compose_log(instance, cursor.get("pos"))
            else:
                found = await asyncio.to_thread(read_since, instance.log_file, cursor.get("pos"), cursor.get("inode"))
            counter = odoolog.Counter()
            for line in found["lines"]:
                counter.line(line)
            if counter.logins:
                kept += self.archive.add(key, counter.logins, now)
            cursor = {"pos": found["pos"], "inode": found["inode"]}
            self.save_cursor(key, cursor)
            if not found.get("more"):
                break
        return kept

    async def round(self, now: float | None = None) -> None:
        async with self._lock:
            for inst in self.instances():
                if not self.covers(inst):
                    continue
                try:
                    await self.read(inst, now)
                except (OSError, ops.LogUnavailable, ValueError) as exc:
                    _logger.info("the logins of %s are not read: %s", inst.key, exc)
                except Exception:  # noqa: BLE001 - one instance must not stop the others
                    _logger.exception("the logins of %s", inst.key)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        await asyncio.sleep(30)
        while True:
            started = time.time()
            try:
                await self.round()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the reading must not stop
                _logger.exception("the round of the logins")
            await asyncio.sleep(max(5.0, EVERY - (time.time() - started)))
