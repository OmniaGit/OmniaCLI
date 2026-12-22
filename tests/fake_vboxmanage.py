# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A VBoxManage for the tests (test_vbox.py): its VMs live in the JSON file
FAKE_VBOX_STATE; it answers the commands vbox.py gives as VirtualBox 7.0
does (the output's shape seen on VirtualBox 7.0.26), and every call is
appended to the state's calls."""

import datetime
import json
import os
import shutil
import sys
import uuid
import xml.etree.ElementTree as ElementTree
from pathlib import Path

STATE = Path(os.environ["FAKE_VBOX_STATE"])


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def fail(message: str, code: int = 1):
    print(f"VBoxManage: error: {message}")
    save()
    sys.exit(code)


state = json.loads(STATE.read_text())
state["calls"].append(sys.argv[1:])


def save():
    # whole or not at all: another call may be reading it at the same time
    tmp = STATE.with_name(f"{STATE.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=1))
    os.replace(tmp, STATE)


def find(ref: str) -> dict:
    for vm in state["vms"]:
        if ref in (vm["uuid"], vm["name"]):
            return vm
    fail(f"Could not find a registered machine named '{ref}'")


def option(args: list, name: str, default=None):
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return default


def info(vm: dict) -> str:
    lines = [f'name="{vm["name"]}"', 'groups="/"', f'ostype="{vm["ostype"]}"', f'UUID="{vm["uuid"]}"',
             f'CfgFile="{vm["folder"]}/{vm["name"]}.vbox"', f'memory={vm["memory"]}', f'cpus={vm["cpus"]}',
             f'VMState="{vm["state"]}"', 'storagecontrollername0="SATA"',
             # UTC, as VirtualBox 7.0.26 writes it; a test sets "since" to make a VM just started
             f'VMStateChangeTime="{vm.get("since", "2020-01-01T00:00:00.000000000")}"',
             f'"SATA-0-0"="{vm["disk"]}"', '"SATA-ImageUUID-0-0"="5be00c4c-0e8d-45d9-aae4-bbe03d8dafc5"',
             '"SATA-1-0"="' + vm.get("dvd", "/isos/debian.iso") + '"', '"SATA-IsEjected-1-0"="off"', '"IDE-1-0"="emptydrive"']
    for n in range(1, 9):
        nic = vm["nics"].get(str(n))
        lines.append(f'nic{n}="{nic[0] if nic else "none"}"')
        if nic:
            lines.append(f'macaddress{n}="{nic[1]}"')
            if nic[0] in ("bridged", "hostonly") and len(nic) > 2:
                lines.append(f'{"bridge" if nic[0] == "bridged" else "hostonly"}adapter{n}="{nic[2]}"')
    if vm["state"] == "running" and vm.get("booted"):
        # as VirtualBox 7.0.26 shows it for a running VM with Guest Additions
        lines.append(f'GuestAdditionsRunLevel={vm.get("guest_level", 2)}')
    return "\n".join(lines)


def guest_run(vm: dict, args: list):
    if vm["state"] != "running":
        fail(f"Machine \"{vm['name']}\" is not running (currently {vm['state']})!")
    if not vm.get("booted"):
        fail("Waiting for guest process (flags 0x1) failed: The guest execution service is not ready (yet)")
    password = Path(option(args, "--passwordfile")).read_text()
    if option(args, "--username") != vm.get("guest_user", "root") or password != vm["root_password"]:
        fail("The guest process could not be started: authentication failure")
    exe = option(args, "--exe")
    rest = args[args.index("--") + 1:] if "--" in args else []
    script = vm.get("scripts", {}).get(exe)
    if script is not None:
        # a program of the guest: its output, then 32 + its exit code when it fails, as VirtualBox 7.0.26 does
        vm.setdefault("ran", []).append([exe, *rest])
        envs = [a.split("=", 1)[1] for a in args[:args.index("--exe")] if a.startswith("--putenv=")]
        if envs:
            vm.setdefault("envs", []).append([exe, *envs])
        print(script.get("output", ""), flush=True)
        if script.get("creates_last_arg") and rest:
            # a program that writes the file its last argument names, on a
            # shared folder's drive letter: the file appears on the host
            letter, _, inside = rest[-1].partition(":\\")
            folder = next(f for f in vm.get("shared_folders", []) if f["mount_point"].upper() == f"{letter.upper()}:")
            target = Path(folder["path"]).joinpath(*inside.split("\\"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(script.get("content", "made in the guest\n"))
        if script.get("sleep"):
            # a long program (stopped by its job)
            save()
            import time
            time.sleep(script["sleep"])
        if script.get("exit"):
            save()
            sys.exit(32 + script["exit"])
        return
    if exe == "/bin/true":
        return
    if exe == "C:\\Windows\\System32\\shutdown.exe" and rest == ["/s", "/t", "0"]:
        # Windows shutting itself down (vbox_windows)
        vm.setdefault("ran", []).append([exe, *rest])
        vm.update(state="poweroff", booted=False)
        return
    if exe == "/bin/mkdir" and rest == ["-p", "-m", "700", "/root/.omniacli-vm"]:
        vm["guest_dir"] = rest[-1]
        return
    if exe == "/bin/cat" and rest == ["/proc/sys/kernel/random/boot_id"]:
        print(vm["boot_id"])
        return
    if exe == "/bin/cat" and rest == ["/etc/ssh/ssh_host_ed25519_key.pub"]:
        print(vm["host_key"] + " root@" + vm.get("hostname", "template"))
        return
    if exe == "/bin/sh" and rest[:1] == ["-c"] and "OMNIACLI_PORT" in rest[1]:
        print(vm.get("omniacli_port", "8090"))
        return
    if exe == "/bin/sh" and rest == ["/root/.omniacli-vm/first_run.sh"]:
        files = vm.get("guest_files", {})
        if state.get("fail_first_run"):
            print("root (/dev/sda1) is not the last partition of /dev/sda")
            save()
            sys.exit(1)
        params = dict(line.split("=", 1) for line in files["params"].splitlines())
        vm["first_run"] = {k: v.strip("'") for k, v in params.items()}
        vm["authorized_keys"] = files["authorized_keys"]
        vm["sshd_block"] = files["sshd_block"]
        vm["hostname"] = vm["first_run"]["VM_HOSTNAME"]
        vm["root_password"] = files["root_password"].strip()
        vm["guest_files"] = {}
        print("--- done")
        return
    if exe == "/bin/systemctl" and rest == ["reboot"]:
        vm["boot_id"] = str(uuid.uuid4())
        write_properties(vm)
        fail("The guest process was terminated")
    fail(f"fake: no such guest command {exe} {rest}")


def write_properties(vm: dict):
    stamp = now()
    props, n = {}, 0
    for number in sorted(vm["nics"]):
        kind, mac = vm["nics"][number]
        ip = "10.0.2.15" if kind == "nat" else vm.get("host_only_ip", "192.168.56.120")
        props[f"/VirtualBox/GuestInfo/Net/{n}/MAC"] = [mac, stamp]
        props[f"/VirtualBox/GuestInfo/Net/{n}/V4/IP"] = [ip, stamp]
        n += 1
    props["/VirtualBox/GuestInfo/Net/Count"] = [str(n), stamp]
    vm["properties"] = props


args = sys.argv[1:]
command = args[0] if args else ""
if command == "list" and args[1:] == ["vms"]:
    for vm in state["vms"]:
        print(f'"{vm["name"]}" {{{vm["uuid"]}}}')
elif command == "showvminfo" and state.get("not_ready"):
    # another VBoxManage reads it now (seen on 7.0.26)
    state["not_ready"] -= 1
    fail("The object is not ready")
elif command == "showvminfo" and "--machinereadable" in args:
    print(info(find(args[1])))
elif command == "showvminfo":
    # the human output, as VirtualBox 7.0.26 shows a shared folder in it
    vm = find(args[1])
    print(f"Name:                        {vm['name']}\nState:                       {vm['state']}")
    print("\nShared folders:\n")
    for folder in vm.get("shared_folders", []):
        line = f"Name: '{folder['name']}', Host path: '{folder['path']}' ({folder.get('kind', 'machine')} mapping), {'readonly' if folder.get('readonly') else 'writable'}"
        if folder.get("automount"):
            line += ", auto-mount"
        if folder.get("mount_point"):
            line += f", mount-point: '{folder['mount_point']}'"
        print(line)
elif command == "sharedfolder":
    vm = find(args[2])
    folders = vm.setdefault("shared_folders", [])
    name = option(args, "--name")
    if args[1] == "add":
        if vm["state"] != "poweroff" and "--transient" not in args:
            fail(f"fake: {vm['name']} is {vm['state']}: a permanent shared folder needs it stopped")
        if any(f["name"] == name for f in folders):
            fail(f"Shared folder named '{name}' already exists")
        point = next((a.split("=", 1)[1] for a in args if a.startswith("--auto-mount-point=")), "")
        folders.append({"name": name, "path": option(args, "--hostpath"), "automount": "--automount" in args,
                        "mount_point": point, "readonly": "--readonly" in args})
    elif args[1] == "remove":
        if not any(f["name"] == name for f in folders):
            fail(f"Could not find a shared folder named '{name}'")
        vm["shared_folders"] = [f for f in folders if f["name"] != name]
elif command == "getextradata" and args[2] == "enumerate":
    for key, value in find(args[1])["extradata"].items():
        print(f"Key: {key}, Value: {value}")
elif command == "getextradata":
    value = find(args[1])["extradata"].get(args[2])
    print("No value set!" if value is None else f"Value: {value}")
elif command == "setextradata":
    vm = find(args[1])
    if len(args) > 3:
        vm["extradata"][args[2]] = args[3]
    else:
        vm["extradata"].pop(args[2], None)
elif command == "showmediuminfo":
    disk = state["disks"].get(args[2])
    if disk is None:
        fail(f"Could not find file for the medium '{args[2]}'")
    print(f"UUID:           x\nLocation:       {args[2]}\nStorage format: {disk['format']}\n"
          f"Format variant: dynamic default\nCapacity:       {disk['capacity']} MBytes\n"
          f"Size on disk:   {disk.get('on_disk', 1)} MBytes")
elif command == "modifymedium":
    disk = state["disks"][args[2]]
    print("0%...10%...20%...30%...40%...50%...60%...70%...80%...90%...100%")
    if disk["format"] == "VDI":
        disk["capacity"] = int(option(args, "--resize"))
elif command == "clonevm":
    source = find(args[1])
    name = option(args, "--name")
    base = option(args, "--basefolder", "/home/user/VirtualBox VMs")
    clone = json.loads(json.dumps(source))
    clone.update(name=name, uuid=str(uuid.uuid4()), folder=f"{base}/{name}", disk=f"{base}/{name}/{name}.vdi",
                 state="poweroff", booted=False, properties={})
    clone["nics"] = {k: [v[0], uuid.uuid4().hex[:12].upper()] for k, v in source["nics"].items()}
    state["disks"][clone["disk"]] = dict(state["disks"][source["disk"]])
    state["vms"].append(clone)
    print(f'0%...100%\nMachine has been successfully cloned as "{name}"')
elif command == "--version":
    print(state.get("version", "7.0.26r168464"))
elif command == "list" and args[1] in ("bridgedifs", "hostonlyifs"):
    for name in state.get(args[1], []):
        print(f"Name:            {name}\nGUID:            x\nVBoxNetworkName: HostInterfaceNetworking-{name}\n")
elif command == "registervm":
    # the test's .vbox carries the VM's state
    if state.get("register_fails"):
        fail("fake: the settings file cannot be read")
    vm = json.loads(ElementTree.parse(args[1]).getroot().get("fake"))
    folder = str(Path(args[1]).parent)
    vm.update(folder=folder, disk=f"{folder}/{Path(vm['disk']).name}")
    state["vms"].append(vm)
elif command == "unregistervm":
    state["vms"].remove(find(args[1]))
elif command == "storageattach":
    vm = find(args[1])
    vm["dvd"] = option(args, "--medium")
elif command == "modifyvm":
    vm = find(args[1])
    for n in vm["nics"]:
        if option(args, f"--nic{n}"):
            vm["nics"][n][0] = option(args, f"--nic{n}")
    vm["cpus"] = int(option(args, "--cpus", vm["cpus"]))
    vm["memory"] = int(option(args, "--memory", vm["memory"]))
elif command == "startvm":
    vm = find(args[1])
    vm.update(state="running", booted=True, boot_id=str(uuid.uuid4()))
    write_properties(vm)
    print(f'VM "{vm["name"]}" has been successfully started.')
elif command == "controlvm":
    vm = find(args[1])
    if vm["state"] not in ("running", "paused"):
        fail(f"Machine '{vm['name']}' is not currently running")
    if args[2] == "acpipowerbutton" and vm.get("ignores_acpi"):
        pass
    elif args[2] in ("acpipowerbutton", "poweroff"):
        vm.update(state="poweroff", booted=False)
    elif args[2] == "resume":
        vm.update(state="running")
elif command == "guestcontrol":
    vm, sub = find(args[1]), args[2]
    if sub == "run":
        guest_run(vm, args[3:])
    elif sub == "mkdir":
        if Path(option(args, "--passwordfile")).read_text() != vm["root_password"]:
            fail("authentication failure")
    elif sub == "copyto":
        if Path(option(args, "--passwordfile")).read_text() != vm["root_password"]:
            fail("authentication failure")
        target = option(args, "--target-directory")
        # VirtualBox 7.0.26 refuses a folder that exists without the trailing /
        if not target.endswith("/") or target.rstrip("/") != vm.get("guest_dir"):
            fail(f'Destination "{target}" on the guest already exists and is a directory')
        sources = [a for a in args[3:] if a.startswith("/") and a != target and a != option(args, "--passwordfile")]
        files = vm.setdefault("guest_files", {})
        for source in sources:
            files[Path(source).name] = Path(source).read_text()
        vm["copied_to"] = target
    else:
        fail(f"fake: guestcontrol {sub}")
elif command == "metrics" and args[1] == "setup":
    find(args[-1])["collected"] = True
elif command == "metrics" and args[1] == "query":
    vm = find(args[2])
    print("Object          Metric                                   Values\n" + "-" * 15 + " " + "-" * 40 + " " + "-" * 44)
    if vm["state"] == "running" and vm.get("collected") is False:
        # VirtualBox until "metrics setup": the lines, no value
        print(f'{vm["name"]:<15} CPU/Load/User{" " * 28}\n{vm["name"]:<15} CPU/Load/Kernel{" " * 26}')
    elif vm["state"] == "running":
        print(f'{vm["name"]:<15} CPU/Load/User{" " * 28}{vm.get("cpu_user", "1.50")}%')
        print(f'{vm["name"]:<15} CPU/Load/Kernel{" " * 26}{vm.get("cpu_kernel", "2.25")}%')
        if "RAM" in args[3]:
            print(f'{vm["name"]:<15} RAM/Usage/Used{" " * 27}{vm.get("ram_kb", 1101532)} kB')
elif command == "debugvm" and args[2] == "statistics":
    vm = find(args[1])
    if vm["state"] != "running":
        fail(f"Machine '{args[1]}' is not currently running.")
    rx, tx = vm.get("net", [1000, 500])
    vm["net"] = [rx + 5000, tx + 2500]
    print('<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n<Statistics>\n'
          f'<Counter c="{rx}" unit="bytes" name="/Public/NetAdapter/0/BytesReceived"/>\n'
          f'<Counter c="{tx}" unit="bytes" name="/Public/NetAdapter/0/BytesTransmitted"/>\n'
          '<U32 val="0" unit="" name="/Public/NetAdapter/0/e1000"/>\n</Statistics>')
elif command == "guestproperty" and args[1] == "enumerate":
    for key, (value, stamp) in sorted(find(args[2]).get("properties", {}).items()):
        print(f"{key:<40} = '{value}'{' ' * 10}@ {stamp}")
else:
    fail(f"fake: no command {args}")
save()
