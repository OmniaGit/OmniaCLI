# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The screen of a VirtualBox VM, seen and used from outside: a program of
its own (vboxscreen.py <uuid>), one for each page that looks at it, run by
screens.py. VirtualBox's Python binding, which comes with it, is native code
that may wait or crash: here it takes nobody else with it. No extension pack,
nothing in the guest; what the guest shows before Windows starts is seen too.

It writes messages, each a length (4 bytes, big endian) and then
- JSON: {"state": "off"} (the VM does not run: it waits for it),
  {"state": "on", "absolute": whether the pointer goes where it is put},
  {"error": why it ends};
- a frame: width, height, how many strips (2 bytes each), for each strip its
  first row and its rows (2 bytes each), and their pixels (RGBA), zlib. Only
  the strips that changed are sent.
It reads lines of JSON: {"ack": 1} the frame is drawn, send the next (so a
slow link gets fewer frames, never late ones); {"all": 1} the whole screen
again; {"m": [x, y, wheel, buttons]}; {"k": [scancodes]}.

Measured on a 1024x768 Windows 10 desktop: 35 ms to read the screen, 1 ms
when nothing changed, 80 ms more when all of it did (VirtualBox's own PNG
takes 210 ms on it)."""

import json
import os
import select
import struct
import sys
import time
import zlib

ROWS = 16  # of a strip
FASTEST, IDLE = 0.07, 0.4  # seconds between two looks: something moves, nothing does
MOVING = 3.0  # seconds after the last change or input it looks often
FOLDERS = ("/usr/lib/virtualbox", "/opt/VirtualBox")


def changed(old: bytes, new: bytes, width: int, height: int) -> "list[tuple[int, int]]":
    """[(first row, rows)] of the strips that differ, those that touch as one."""
    line, out = width * 4, []
    if old == new:
        return out
    for y in range(0, height, ROWS):
        rows = min(ROWS, height - y)
        if old[y * line:(y + rows) * line] != new[y * line:(y + rows) * line]:
            if out and sum(out[-1]) == y:
                out[-1] = (out[-1][0], out[-1][1] + rows)
            else:
                out.append((y, rows))
    return out


def frame(data: bytes, width: int, height: int, strips: "list[tuple[int, int]]") -> bytes:
    line = width * 4
    head = struct.pack(">HHH", width, height, len(strips)) + b"".join(struct.pack(">HH", *s) for s in strips)
    return head + zlib.compress(b"".join(data[y * line:(y + n) * line] for y, n in strips), 1)


def binding():
    """(xpcom components, the VirtualBox object)."""
    folder = os.environ.get("VBOX_PROGRAM_PATH") or next((f for f in FOLDERS if os.path.isdir(f)), FOLDERS[0])
    os.environ["VBOX_PROGRAM_PATH"] = folder
    sys.path[:0] = [folder + "/sdk/bindings/xpcom/python", folder]
    import xpcom.vboxxpcom  # noqa: F401, I001 - first: it readies the binding
    import xpcom.components
    found = xpcom.components
    return found, found.classes["@virtualbox.org/VirtualBox;1"].createInstance(found.interfaces.IVirtualBox)


class Screen:
    """The VM's console, taken while it runs and left when it stops: a VM
    whose console is held cannot be started again."""

    def __init__(self, uuid: str):
        self.components, vbox = binding()
        self.machine = vbox.findMachine(uuid)
        self.session = None
        self.at = (0, 0)

    @property
    def running(self) -> bool:
        return self.machine.state in (self.components.interfaces.MachineState.Running,
                                      self.components.interfaces.MachineState.Paused)

    def take(self) -> bool:
        session = self.components.classes["@virtualbox.org/Session;1"].createInstance(
            self.components.interfaces.ISession)
        self.machine.lockMachine(session, self.components.interfaces.LockType.Shared)
        self.session = session
        return bool(session.console.mouse.absoluteSupported)

    def leave(self) -> None:
        session, self.session = self.session, None
        if session is not None:
            try:
                session.unlockMachine()
            except Exception:  # noqa: BLE001 - the VM stopped: it let us go
                pass

    def shot(self) -> "tuple[int, int, bytes]":
        display = self.session.console.display
        width, height = display.getScreenResolution(0)[:2]
        if not width or not height:
            return 0, 0, b""
        return width, height, bytes(display.takeScreenShotToArray(
            0, width, height, self.components.interfaces.BitmapFormat.RGBA))

    def mouse(self, x: int, y: int, wheel: int, buttons: int) -> None:
        mouse = self.session.console.mouse
        if mouse.absoluteSupported:
            mouse.putMouseEventAbsolute(x + 1, y + 1, wheel, 0, buttons)
        else:
            mouse.putMouseEvent(x - self.at[0], y - self.at[1], wheel, 0, buttons)
        self.at = (x, y)

    def keys(self, codes: "list[int]") -> None:
        self.session.console.keyboard.putScancodes(codes)


def send(data) -> None:
    payload = data if isinstance(data, bytes) else json.dumps(data).encode()
    out = sys.stdout.buffer
    out.write(struct.pack(">I", len(payload)) + payload)
    out.flush()


class Lines:
    """The lines on the standard input, waited for no longer than asked."""

    def __init__(self):
        self.rest = b""

    def read(self, seconds: float) -> "list[dict] | None":
        """None: whoever looked has gone."""
        if not select.select([0], [], [], max(0.0, seconds))[0]:
            return []
        data = os.read(0, 65536)
        if not data:
            return None
        *lines, self.rest = (self.rest + data).split(b"\n")
        return [json.loads(line) for line in lines if line.strip()]


def serve(screen) -> None:
    lines, told = Lines(), ""
    old, size, ready, whole = b"", (0, 0), True, True
    moved, looked = time.monotonic(), 0.0
    while True:
        now = time.monotonic()
        gap = FASTEST if now - moved < MOVING else IDLE
        asked = lines.read(gap - (now - looked) if ready else 0.25)
        if asked is None:
            return
        try:
            if not screen.running:
                screen.leave()
                if told != "off":
                    told = "off"
                    send({"state": "off"})
                    old, ready, whole = b"", True, True
                time.sleep(0.3)
                continue
            if screen.session is None:
                absolute = screen.take()
                told = "on"
                send({"state": "on", "absolute": absolute})
            for one in asked:
                if "ack" in one:
                    ready = True
                elif "all" in one:
                    whole = ready = True
                elif "m" in one:
                    screen.mouse(*map(int, one["m"]))
                elif "k" in one:
                    screen.keys([int(k) & 0xFF for k in one["k"]])
                if "ack" not in one:
                    moved = time.monotonic()
            if not ready or time.monotonic() - looked < FASTEST:
                continue
            looked = time.monotonic()
            width, height, data = screen.shot()
        except (BrokenPipeError, KeyError, ValueError, TypeError):
            raise
        except Exception:  # noqa: BLE001 - it is starting or stopping: looked at again
            screen.leave()
            time.sleep(0.3)
            continue
        # a slow look never takes more than half of the time
        looked = max(looked, 2 * time.monotonic() - looked - FASTEST)
        if not data:
            continue
        strips = [(0, height)] if whole or (width, height) != size else changed(old, data, width, height)
        if strips:
            send(frame(data, width, height, strips))
            old, size, ready, whole = data, (width, height), False, False
            moved = time.monotonic()


def main() -> None:
    try:
        screen = Screen(sys.argv[1])
        try:
            serve(screen)
        finally:
            screen.leave()
    except BrokenPipeError:
        pass
    except Exception as exc:  # noqa: BLE001 - said on the page
        send({"error": f"{type(exc).__name__}: {exc}"[:300]})


if __name__ == "__main__":
    main()
