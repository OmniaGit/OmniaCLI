# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The screen of a virtual machine in a page: a program that shows it
(VmType.screen_command, vboxscreen.py) joined to the browser's WebSocket,
which reaches a linked OmniaCLI as that of a shell does."""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
from typing import Callable

from starlette.websockets import WebSocket, WebSocketDisconnect

LARGEST = 256 << 20  # of a message
LOOK = 1.0  # seconds between two looks at whether the machine is held


async def serve(websocket: WebSocket, command: list[str], env: dict[str, str], held: Callable[[], str]) -> str:
    """Until one side ends; why the program ended, "" when the page did.
    held() -> why nobody may use the mouse and the keyboard now (a build
    works there): they are dropped here, whatever the page sends."""
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=env)
    said = ""

    async def shown() -> str:
        while True:
            try:
                size, = struct.unpack(">I", await process.stdout.readexactly(4))
                if size > LARGEST:
                    return "it answered nonsense"
                data = await process.stdout.readexactly(size)
            except asyncio.IncompleteReadError:
                return "its program ended"
            if data[:1] == b"{":
                message = json.loads(data)
                if "error" in message:
                    return message["error"]
                await websocket.send_text(json.dumps(message))
            else:
                await websocket.send_bytes(data)

    async def used() -> str:
        while True:
            try:
                message = json.loads(await websocket.receive_text())
            except (WebSocketDisconnect, KeyError):
                return ""
            except ValueError:
                continue
            if not isinstance(message, dict) or (held() and not {"ack", "all"} & set(message)):
                continue
            process.stdin.write(json.dumps(message).encode() + b"\n")
            await process.stdin.drain()

    async def told() -> str:
        before = None
        while True:
            why = held()
            if why != before:
                before = why
                await websocket.send_text(json.dumps({"held": why}))
            await asyncio.sleep(LOOK)

    tasks = [asyncio.ensure_future(one()) for one in (shown, used, told)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            # a page gone while something was sent to it is not an error
            with contextlib.suppress(WebSocketDisconnect, RuntimeError, ConnectionError):
                said = said or task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # its input closed, it leaves the machine by itself: killed, VirtualBox would notice later
        with contextlib.suppress(ProcessLookupError, ConnectionError):
            process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    return said
