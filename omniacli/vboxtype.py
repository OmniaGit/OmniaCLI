# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The virtual machine types vbox_linux and vbox_windows: a VirtualBox VM
of OmniaCLI's user on this computer, through VBoxManage (vbox.py).

Its settings: vm, the VirtualBox VM (name or UUID); shutdown, how it is
shut down (acpi: the power button, the guest shuts down by itself;
poweroff: at once, for a VM whose guest does not answer the power button);
shutdown_timeout, how long a shutdown may take.

Started headless; ready when its Guest Additions report the service that
guestcontrol needs (run level 2 or more, showvminfo GuestAdditionsRunLevel).
The commands run in its guest are a later step.
"""

from __future__ import annotations

import asyncio
import datetime
import shutil
import sys
import tempfile
import time
from pathlib import Path

from . import vbox, vboxscreen
from .config import ConfigError
from .plugin_api import VM_TYPE_API, Field, Job, JobFailed, VirtualMachine, VmHost, VmShare, VmState, VmType, VmUsage
from .vmshares import LETTERS, VBOX_PREFIX

DEFAULT_SHUTDOWN_TIMEOUT = 300
# how long a VM must have been running before it is shut down: a Windows
# guest powered off a few seconds after its Guest Additions answered came
# back at its "Recovery" screen at the next start (seen twice on the build
# VM, 2026-12-12): it was still starting
DEFAULT_SETTLE = 180
MAX_SETTLE = 3600
# the Guest Additions' run level guestcontrol needs
READY_LEVEL = 2
POWEROFF_TIMEOUT = 60.0

# VirtualBox's states (VMState) as VM_STATES
_STATES = {
    "poweroff": "stopped", "aborted": "stopped", "saved": "stopped",
    "running": "running", "paused": "paused",
    "starting": "starting", "restoring": "starting",
    "stopping": "stopping", "saving": "stopping",
}


# the memory each VM was given, read again after MEMORY_EVERY seconds: {vm: (when, bytes)}
_GIVEN: dict = {}
MEMORY_EVERY = 60.0


async def _memory_given(name: str) -> int | None:
    """The memory the VM was given (its settings), in bytes."""
    now = time.monotonic()
    if name not in _GIVEN or now - _GIVEN[name][0] >= MEMORY_EVERY:
        try:
            _GIVEN[name] = (now, (await vbox.machine(name)).memory_mb * 1048576 or None)
        except vbox.VBoxError:
            return None
    return _GIVEN[name][1]


class VBoxLinux(VmType):
    name = "vbox_linux"
    label = "VirtualBox VM"
    api_version = VM_TYPE_API
    uses_credentials = True
    default_user = vbox.GUEST_USER
    # how it may be shut down, the first the default, with their labels
    shutdowns = (("acpi", "The power button: the system shuts down by itself"),
                 ("poweroff", "Power off at once: for a VM that does not answer the power button"))

    def available(self) -> str | None:
        return None if vbox.available() else f"{vbox.VBOXMANAGE} is not on the PATH of OmniaCLI's user"

    def parse_options(self, data: dict, where: str) -> dict:
        vm = str(data.get("vm") or "").strip()
        if not vm:
            raise ConfigError(f"{where}: vm names no VirtualBox VM")
        ways = [w for w, _ in self.shutdowns]
        shutdown = str(data.get("shutdown") or ways[0])
        if shutdown not in ways:
            raise ConfigError(f"{where}: shutdown is {' or '.join(ways)}, not {shutdown!r}")
        try:
            timeout = int(data.get("shutdown_timeout") or DEFAULT_SHUTDOWN_TIMEOUT)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: shutdown_timeout is a number of seconds") from None
        if not 10 <= timeout <= 3600:
            raise ConfigError(f"{where}: shutdown_timeout from 10 to 3600 seconds")
        try:
            settle = int(DEFAULT_SETTLE if data.get("settle") in (None, "") else data["settle"])
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: settle is a number of seconds") from None
        if not 0 <= settle <= MAX_SETTLE:
            raise ConfigError(f"{where}: settle from 0 to {MAX_SETTLE} seconds")
        return {"vm": vm, "shutdown": shutdown, "shutdown_timeout": timeout, "settle": settle}

    def options_to_dict(self, options: dict) -> dict:
        out = {"vm": options["vm"]}
        if options["shutdown"] != self.shutdowns[0][0]:
            out["shutdown"] = options["shutdown"]
        if options["shutdown_timeout"] != DEFAULT_SHUTDOWN_TIMEOUT:
            out["shutdown_timeout"] = options["shutdown_timeout"]
        if options["settle"] != DEFAULT_SETTLE:
            out["settle"] = options["settle"]
        return out

    def fields(self) -> list[Field]:
        return [
            Field("vm", "VirtualBox VM", required=True, placeholder="OdooPLM 2.12 Compile",
                  help="its name or UUID, as VBoxManage list vms shows it"),
            Field("shutdown", "Shut down", kind="select", default=self.shutdowns[0][0], choices=self.shutdowns),
            Field("shutdown_timeout", "Shutdown wait (s)", kind="number", default=DEFAULT_SHUTDOWN_TIMEOUT,
                  help="how long the system may take to shut down"),
            Field("settle", "Running at least (s)", kind="number", default=DEFAULT_SETTLE,
                  help="before a shut down or restart, the time since its start: a system still "
                       "starting may not survive it (0: none). Power off does not wait"),
        ]

    def lock_keys(self, vm: VirtualMachine) -> list[str]:
        # the Virtual machines page's jobs on the same VM (a VM made from a template)
        return [f"vms/{vm.options['vm']}"]

    def describe(self, vm: VirtualMachine) -> str:
        return f"VirtualBox VM {vm.options['vm']}"

    async def _machine(self, vm: VirtualMachine) -> vbox.Machine:
        try:
            return await vbox.machine(vm.options["vm"])
        except vbox.VBoxError as exc:
            raise JobFailed(f"{vm.name}: the VirtualBox VM {vm.options['vm']}: {exc}") from None

    async def state(self, vm: VirtualMachine) -> VmState:
        try:
            m = await vbox.machine(vm.options["vm"])
        except vbox.VBoxError as exc:
            text = str(exc)
            if "could not find" in text.lower():
                return VmState("missing", f"no VirtualBox VM {vm.options['vm']}")
            return VmState("unknown", text)
        state = _STATES.get(m.state, "unknown")
        detail = m.state if m.state != state else ""
        ready = state == "running" and m.guest_level >= READY_LEVEL
        if state == "running" and not ready:
            detail = "its Guest Additions do not answer yet"
        return VmState(state, detail, ready)

    async def _wait(self, job: Job, vm: VirtualMachine, done, timeout: float, what: str) -> vbox.Machine:
        """Until done(machine), at most timeout seconds; the last machine read."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            m = await self._machine(vm)
            if done(m):
                return m
            if asyncio.get_running_loop().time() > deadline:
                raise JobFailed(f"{vm.name}: {what} within {timeout:.0f} s "
                                f"(it is {m.state}, Guest Additions run level {m.guest_level})")
            await asyncio.sleep(vbox.POLL)

    async def start(self, job: Job, vm: VirtualMachine) -> None:
        m = await self._machine(vm)
        try:
            if m.stopped:
                job.log(f"Starting the VirtualBox VM {m.name} without a window")
                await vbox.start_vm(m)
            elif m.state == "paused":
                job.log(f"Resuming the paused VirtualBox VM {m.name}")
                await vbox.vbox("controlvm", m.uuid, "resume")
            elif m.state == "running":
                job.log(f"{m.name} is running already")
        except vbox.VBoxError as exc:
            raise JobFailed(f"{vm.name}: {exc}") from None
        job.log(f"Waiting for its Guest Additions (at most {vbox.READY_TIMEOUT:.0f} s)")
        await self._wait(job, vm, lambda m: m.state == "running" and m.guest_level >= READY_LEVEL,
                         vbox.READY_TIMEOUT, "its Guest Additions did not answer (are they installed?)")
        job.log(f"{vm.name} is running and takes commands")

    async def _settle(self, job: Job, vm: VirtualMachine, m: vbox.Machine) -> None:
        """Wait until it has been running settle seconds (from VMStateChangeTime)."""
        if m.state != "running" or not m.state_since or not vm.options["settle"]:
            return
        now = datetime.datetime.now(datetime.timezone.utc)
        left = vm.options["settle"] - (now - m.state_since).total_seconds()
        if left > 0:
            job.log(f"{vm.name} started {vm.options['settle'] - left:.0f} s ago: waiting {left:.0f} s more "
                    f"before shutting it down (its setting: running at least {vm.options['settle']} s)")
            await asyncio.sleep(left)

    async def _stop(self, job: Job, vm: VirtualMachine, how: str, timeout: float, settle: bool = True) -> None:
        m = await self._machine(vm)
        if m.stopped:
            job.log(f"{m.name} is {m.state} already")
            return
        if settle:
            await self._settle(job, vm, m)
        job.log("Pressing its power button" if how == "shutdown" else "Powering it off")
        try:
            await vbox.stop_vm(m, how)
        except vbox.VBoxError as exc:
            raise JobFailed(f"{vm.name}: {exc}") from None
        what = "its system did not shut down (Power off stops it at once)" if how == "shutdown" else "it did not stop"
        m = await self._wait(job, vm, lambda m: m.stopped, timeout, what)
        job.log(f"{vm.name} is {m.state}")

    async def shutdown(self, job: Job, vm: VirtualMachine, host: VmHost | None = None) -> None:
        if vm.options["shutdown"] == "poweroff":
            job.log("Its settings shut it down by powering it off")
            await self._stop(job, vm, "poweroff", POWEROFF_TIMEOUT)
        else:
            await self._stop(job, vm, "shutdown", vm.options["shutdown_timeout"])

    async def poweroff(self, job: Job, vm: VirtualMachine) -> None:
        # asked for at once (a VM that hangs): no wait
        await self._stop(job, vm, "poweroff", POWEROFF_TIMEOUT, settle=False)

    async def usage(self, vm: VirtualMachine) -> VmUsage | None:
        name = vm.options["vm"]
        try:
            cpu, memory = await vbox.load(name)
        except vbox.VBoxError:
            return None
        if cpu is None:
            return None
        try:
            net = await vbox.net_counters(name)
        except vbox.VBoxError:
            net = None
        return VmUsage(cpu=cpu, rx_bytes=net[0] if net else None, tx_bytes=net[1] if net else None,
                       memory=memory, memory_total=await _memory_given(name) if memory is not None else None)

    async def disks(self, vm: VirtualMachine) -> list[dict]:
        """Its first hard disk: its capacity, and as used the space its file
        takes on the host (a dynamic disk grows as the guest writes)."""
        try:
            m = await vbox.machine(vm.options["vm"])
            if not m.disk:
                return []
            capacity, on_disk, fmt = await vbox.disk_sizes(m.disk)
        except vbox.VBoxError:
            return []
        return [{"label": m.disk.rsplit("/", 1)[-1], "title": f"{m.disk} ({fmt}): its file on the host against its size",
                 "used": min(on_disk, capacity) if capacity else on_disk, "total": capacity or on_disk}]

    async def apply_shares(self, job: Job, vm: VirtualMachine, shares: list[VmShare]) -> None:
        """Its permanent shared folders named omniacli-<share>, mounted at the
        VM's start on the share's letter; the VM's other shared folders are
        left alone, and a letter one of them takes is not given twice."""
        m = await self._machine(vm)
        if not m.stopped:
            job.log(f"{vm.name} is {m.state}: its shared spaces change at its next start")
            return
        try:
            current = await vbox.shared_folders(m.uuid)
            ours = {f["name"]: f for f in current if f["name"].startswith(VBOX_PREFIX) and f["kind"] == "machine"}
            others = [f for f in current if f["name"] not in ours and f["kind"] == "machine"]
            taken = {f["mount_point"].rstrip(":").upper(): f"its shared folder {f['name']}"
                     for f in others if f["mount_point"]}
            # an auto-mounted folder with no letter gets one from the guest:
            # the highest free, from Z: down (*verified*, Windows 11 guest,
            # VirtualBox 7.0.26: share on Z: and workspace on Y: moved to Y:
            # and X: when a space took Z:); those letters stay theirs
            # (which of them gets which letter is not known here)
            free = [x for x in reversed(LETTERS) if x not in taken]
            lettered = sorted(f["name"] for f in others if f["automount"] and not f["mount_point"])
            for x in free[:len(lettered)]:
                taken[x] = f"the guest's letters for its shared folders {', '.join(lettered)}"
            wanted = {VBOX_PREFIX + s.name: s for s in shares}
            for name, folder in sorted(ours.items()):
                share = wanted.get(name)
                if share is None or folder["path"] != share.path or folder["readonly"] != share.readonly or \
                        folder["mount_point"].rstrip(":").upper() != share.letter:
                    await vbox.remove_shared_folder(m.uuid, name)
                    if share is None:
                        job.log(f"Shared space {name[len(VBOX_PREFIX):]} taken off {vm.name}")
                    del ours[name]
            for name, share in sorted(wanted.items()):
                if name in ours:
                    continue
                letter = share.letter
                if letter and letter in taken:
                    job.log(f"WARNING: {letter}: is taken on {vm.name} by {taken[letter]}: "
                            f"the shared space {share.name} gets no letter there (\\\\vboxsvr\\{name})")
                    letter = ""
                await vbox.add_shared_folder(m.uuid, name, share.path, letter, share.readonly)
                job.log(f"Shared space {share.name} on {vm.name}: "
                        + (f"{letter}: and " if letter else "") + f"\\\\vboxsvr\\{name}"
                        + (", read only" if share.readonly else ""))
        except vbox.VBoxError as exc:
            raise JobFailed(f"{vm.name}: its shared spaces: {exc}") from None

    async def screen_command(self, vm: VirtualMachine) -> list[str]:
        # by its path: it needs nothing of OmniaCLI
        return [sys.executable, vboxscreen.__file__, (await self._machine(vm)).uuid]

    async def credentials_key(self, vm: VirtualMachine) -> str:
        """The VM's UUID: the key of vm_passwords.yaml, where the template
        marking and the VMs made from a template keep root's password."""
        return (await self._machine(vm)).uuid

    async def run_command(self, job: Job, vm: VirtualMachine, host: VmHost, script: str, args: list[str],
                          timeout: float, env: dict[str, str] | None = None) -> None:
        """Through the Guest Additions (guestcontrol run), as the account
        saved for the VM; the password in a file of host.private_dir, never
        on a command line. A Linux guest: script is a program or a script
        with its #! line, by its full path."""
        m = await self._machine(vm)
        account = host.credentials(m.uuid)
        if not account or not account.get("password"):
            raise JobFailed(f"{vm.name}: no account of the VM is saved: give its user and password in the "
                            "machine's form (Change on its page, Objects › Virtual machines)")
        folder = Path(tempfile.mkdtemp(prefix="cmd-", dir=host.private_dir))
        try:
            guest = vbox.Guest(m.uuid, account["password"], folder, user=account.get("user") or vbox.GUEST_USER)
            code = await guest.run(job, script, *args, timeout=timeout, check=False, env=env)
            exit_code = vbox.guest_exit(code)
            if exit_code is None:
                raise JobFailed(f"{vm.name}: VirtualBox could not run {script} (VBoxManage exit {code}): see its log")
            if exit_code:
                raise JobFailed(f"{script} exited with {exit_code} on {vm.name}")
        finally:
            shutil.rmtree(folder, ignore_errors=True)


# the program that shuts Windows down from inside, and its arguments: at once
WINDOWS_SHUTDOWN = (r"C:\Windows\System32\shutdown.exe", "/s", "/t", "0")
# how long asking it may take (it answers at once: about 10 s to stopped,
# seen on the build VM)
WINDOWS_SHUTDOWN_ASK = 60.0


class VBoxWindows(VBoxLinux):
    """A VirtualBox VM with Windows: as vbox_linux, but shut down from
    inside by default, with shutdown /s /t 0 run as its saved account: a
    Windows at its lock screen ignores the power button (*verified* on the
    build VM, Windows 11, 4 of 4 times, 2026-12-13), while shutdown.exe
    stopped it within 10 s (4 of 4). When it cannot be asked
    (no account saved, the Guest Additions do not answer), the power button
    is pressed. Its commands: a program by its full Windows path (cmd.exe
    /c runs a .bat)."""
    name = "vbox_windows"
    label = "VirtualBox VM (Windows)"
    default_user = ""
    shutdowns = (("guest", "From inside: shutdown /s /t 0 as its account (the power button when it cannot)"),
                 ("acpi", "The power button: Windows shuts down by itself (not at its lock screen)"),
                 ("poweroff", "Power off at once: for a VM that does not answer"))

    def fields(self) -> list[Field]:
        found = super().fields()
        found[0] = Field("vm", "VirtualBox VM", required=True, placeholder="OdooPLM 2.12 Compile",
                         help="its name or UUID, as VBoxManage list vms shows it; Windows in it")
        return found

    def describe(self, vm: VirtualMachine) -> str:
        return f"VirtualBox VM {vm.options['vm']} (Windows)"

    async def shutdown(self, job: Job, vm: VirtualMachine, host: VmHost | None = None) -> None:
        if vm.options["shutdown"] != "guest":
            return await super().shutdown(job, vm, host)
        m = await self._machine(vm)
        if m.stopped:
            job.log(f"{m.name} is {m.state} already")
            return
        await self._settle(job, vm, m)
        why = await self._ask_windows(job, vm, m, host)
        if why:
            job.log(f"Windows could not be asked to shut down ({why}): pressing its power button")
            return await self._stop(job, vm, "shutdown", vm.options["shutdown_timeout"], settle=False)
        m = await self._wait(job, vm, lambda m: m.stopped, vm.options["shutdown_timeout"],
                             "Windows did not shut down (Power off stops it at once)")
        job.log(f"{vm.name} is {m.state}")

    async def desktop_login(self, job: Job, vm: VirtualMachine, host: VmHost) -> None:
        """Its account logged in on the desktop, by its keyboard: Enter (away
        from the lock screen), the password typed from a private file
        (keyboardputfile: never on a command line), Enter. Verified on the
        build VM, 2026-12-19: query user showed the account on console
        within seconds. Whether it is logged in is the caller's
        (desktopstep.console_bat)."""
        m = await self._machine(vm)
        account = host.credentials(m.uuid)
        if not account or not account.get("password"):
            raise JobFailed(f"{vm.name}: no account of the VM is saved: give its user and password in the "
                            "machine's form (Change on its page, Objects › Virtual machines)")
        folder = Path(tempfile.mkdtemp(prefix="login-", dir=host.private_dir))
        try:
            secret = folder / "keys"
            secret.touch(mode=0o600)
            secret.write_text(account["password"], encoding="utf-8")
            job.log(f"--- {vm.name}: logging {account.get('user') or 'its account'} in on the desktop "
                    "(its keyboard)")
            await vbox.vbox("controlvm", m.uuid, "keyboardputscancode", "1c", "9c")
            await asyncio.sleep(3)
            await vbox.vbox("controlvm", m.uuid, "keyboardputfile", str(secret))
            await vbox.vbox("controlvm", m.uuid, "keyboardputscancode", "1c", "9c")
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    async def _ask_windows(self, job: Job, vm: VirtualMachine, m: vbox.Machine, host: VmHost | None) -> str:
        """shutdown /s /t 0 run in it; "" when asked, else why not."""
        if m.state != "running" or m.guest_level < READY_LEVEL:
            return f"it is {m.state}, Guest Additions run level {m.guest_level}"
        account = host.credentials(m.uuid) if host else None
        if not account or not account.get("password"):
            return "no account of the VM is saved"
        folder = Path(tempfile.mkdtemp(prefix="shutdown-", dir=host.private_dir))
        try:
            user = account.get("user") or ""
            job.log(f"Asking Windows to shut down: {' '.join(WINDOWS_SHUTDOWN)} as {user}")
            guest = vbox.Guest(m.uuid, account["password"], folder, user=user)
            code = await guest.run(job, *WINDOWS_SHUTDOWN, timeout=WINDOWS_SHUTDOWN_ASK, check=False)
        except (vbox.VBoxError, JobFailed) as exc:
            return str(exc)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        exit_code = vbox.guest_exit(code)
        if exit_code is None:
            return f"VBoxManage exit {code}"
        if exit_code:
            return f"shutdown.exe exited with {exit_code}"
        return ""
