# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Virtual machines (virtualmachines.py): their file, the types as plugins
(plugin_api.VmType), the VirtualBox type (vboxtype.py) against the fake
VBoxManage (fake_vboxmanage.py), and the routes of the Virtual machines page."""

from pathlib import Path

import pytest
import yaml

from omniacli import plugins, vbox, virtualmachines
from omniacli.config import ConfigError
from omniacli.jobs import Job, JobFailed
from omniacli.plugin_api import VM_TYPE_API, VmState, VmType
from omniacli.vboxtype import VBoxLinux, VBoxWindows

from .test_vbox import auth, client, fake_vbox, wait_job  # noqa: F401 (fixtures)

TYPES = {"vbox_linux": VBoxLinux(), "vbox_windows": VBoxWindows()}


# --- the file ----------------------------------------------------------------


def test_machines_file_round_trip(tmp_path):
    path = tmp_path / "virtual_machines.yaml"
    path.write_text(yaml.safe_dump({
        "build": {"type": "vbox_linux", "label": "The build VM", "vm": "OdooPLM 2.12 Compile",
                  "backup": {"vm": "build-2"}},
        "build-2": {"type": "vbox_linux", "vm": "copy", "shutdown": "poweroff", "shutdown_timeout": 60,
                    "backup": {"vm": "build", "link": "office"}},
        "later": {"type": "docker_container", "image": "debian:13"},
    }))
    vms = virtualmachines.load(path, TYPES)
    assert vms["build"].options == {"vm": "OdooPLM 2.12 Compile", "shutdown": "acpi", "shutdown_timeout": 300,
                                     "settle": 180}
    assert str(vms["build-2"].backup) == "build on office"
    assert vms["build"].key == "vm/build"
    # a type not installed: kept with the reason, written back as it was
    assert vms["later"].error == "no plugin of the type docker_container is loaded"
    virtualmachines.save(path, vms, TYPES)
    again = yaml.safe_load(path.read_text())
    assert again["build"] == {"type": "vbox_linux", "label": "The build VM", "backup": {"vm": "build-2"},
                              "vm": "OdooPLM 2.12 Compile"}
    assert again["build-2"]["shutdown"] == "poweroff" and again["build-2"]["shutdown_timeout"] == 60
    assert again["later"] == {"type": "docker_container", "image": "debian:13"}
    assert list(again) == ["build", "build-2", "later"]
    assert virtualmachines.check_backups(vms, {"office"}) == []
    assert virtualmachines.check_backups(vms, set()) == ["build-2: its backup's link office does not exist"]


@pytest.mark.parametrize("data, message", [
    ({"vm": "x"}, "no type"),
    ({"type": "vbox_linux", "vm": "x", "backup": "other"}, "backup is a mapping"),
    ({"type": "vbox_linux", "vm": "x", "backup": {"link": "office"}}, "names no vm"),
    ({"type": "vbox_linux", "vm": "x", "backup": {"vm": "a", "host": "b"}}, "no key host"),
    ({"type": "vbox_linux", "vm": "x", "backup": {"vm": "one"}}, "its own backup"),
])
def test_core_keys_refused(data, message):
    with pytest.raises(ConfigError, match=message):
        virtualmachines.parse_machine("one", data, TYPES)


def test_type_settings_refused_are_kept_as_error():
    assert "vm names no VirtualBox VM" in virtualmachines.parse_machine("one", {"type": "vbox_linux"}, TYPES).error
    vm = virtualmachines.parse_machine("one", {"type": "vbox_linux", "vm": "x", "shutdown": "kick"}, TYPES)
    assert "acpi or poweroff" in vm.error
    with pytest.raises(ConfigError, match="letters"):
        virtualmachines.parse_machine("a b", {"type": "vbox_linux", "vm": "x"}, TYPES)


# --- the types as plugins ------------------------------------------------------


class _EntryPoint:
    def __init__(self, name, cls):
        self.name, self.value, self.dist, self._cls = name, f"pkg:{cls.__name__}", None, cls

    def load(self):
        return self._cls


class GoodType(VmType):
    name, label, api_version = "good", "Good", VM_TYPE_API

    def parse_options(self, data, where):
        return {}

    async def state(self, vm):
        return VmState("stopped")

    async def start(self, job, vm):
        pass

    async def shutdown(self, job, vm):
        pass


class OldType(GoodType):
    name, api_version = "old", 99


class TakenType(GoodType):
    name = "vbox_linux"


class SyncType(GoodType):
    name = "sync"

    def start(self, job, vm):  # not async
        pass


def test_vm_types_load_and_check_the_contract():
    registry = plugins.load_vm_types(entry_points=[_EntryPoint("good", GoodType), _EntryPoint("old", OldType),
                                                   _EntryPoint("sync", SyncType),
                                                   _EntryPoint("vbox_linux", TakenType)])
    builtin, *rest = registry.found
    assert builtin.name == "vbox_linux" and builtin.plugin is not None and builtin.source == "built-in"
    found = {i.name: i for i in rest}
    assert "another plugin already serves the type vbox_linux" in found["vbox_linux"].error
    assert found["good"].plugin is not None
    assert "written for VM type API 99" in found["old"].error
    assert "start must be async def" in found["sync"].error
    # a service plugin's group is not a VM type's
    assert not any(isinstance(p, VmType) for p in plugins.load(builtin=(), entry_points=[]).plugins.values())
    assert GoodType().can_poweroff is False and VBoxLinux().can_poweroff is True


# --- the VirtualBox type --------------------------------------------------------


def _vm(name="build", **options):
    return virtualmachines.parse_machine(name, {"type": "vbox_linux", **options}, TYPES)


async def test_vbox_state_start_and_shutdown(fake_vbox, monkeypatch):
    vbox_type = TYPES["vbox_linux"]
    vm = _vm(vm="debian13")
    # VirtualBox's own word for it beside
    assert await vbox_type.state(vm) == VmState("stopped", "poweroff")
    assert (await vbox_type.state(_vm(vm="nope"))).state == "missing"
    assert vbox_type.lock_keys(vm) == ["vms/debian13"]

    job = Job("j1", "Start", ["vm/build"], "test")
    await vbox_type.start(job, vm)
    assert await vbox_type.state(vm) == VmState("running", "", True)
    assert any("takes commands" in line for line in job.lines)
    calls = fake_vbox()["calls"]
    assert ["startvm", "26b4f8bc-ec48-403b-aa2a-40159342cdae", "--type", "headless"] in calls

    await vbox_type.shutdown(job, vm)
    assert (await vbox_type.state(vm)).state == "stopped"
    assert ["controlvm", "26b4f8bc-ec48-403b-aa2a-40159342cdae", "acpipowerbutton"] in fake_vbox()["calls"]

    # its settings: powered off instead of the power button
    await vbox_type.start(job, vm)
    await vbox_type.shutdown(job, _vm(vm="debian13", shutdown="poweroff"))
    assert [c for c in fake_vbox()["calls"] if c[0] == "controlvm"][-1][-1] == "poweroff"


async def test_a_read_refused_for_another_is_asked_again(fake_vbox, monkeypatch):
    monkeypatch.setattr(vbox, "_READ_AGAIN", 0.01)
    fake_vbox(not_ready=2)
    assert (await TYPES["vbox_linux"].state(_vm(vm="debian13"))).state == "stopped"
    # never without an end, and never what changes something
    fake_vbox(not_ready=99)
    assert "not ready" in (await TYPES["vbox_linux"].state(_vm(vm="debian13"))).detail
    assert fake_vbox()["not_ready"] == 99 - vbox._READ_TRIES


async def test_vbox_waits_fail_with_the_reason(fake_vbox, monkeypatch):
    vbox_type = TYPES["vbox_linux"]
    vm = _vm(vm="debian13")
    job = Job("j1", "Start", ["vm/build"], "test")
    # Guest Additions that never come up: the start fails, the VM runs
    data = fake_vbox()
    data["vms"][0]["guest_level"] = 1
    fake_vbox(vms=data["vms"])
    monkeypatch.setattr(vbox, "READY_TIMEOUT", 0.05)
    with pytest.raises(JobFailed, match="Guest Additions did not answer"):
        await vbox_type.start(job, vm)
    assert (await vbox_type.state(vm)) == VmState("running", "its Guest Additions do not answer yet", False)
    # a guest that ignores the power button: the shutdown fails, Power off stops it
    data = fake_vbox()
    data["vms"][0]["ignores_acpi"] = True
    fake_vbox(vms=data["vms"])
    vm.options["shutdown_timeout"] = 0.05
    with pytest.raises(JobFailed, match="did not shut down"):
        await vbox_type.shutdown(job, vm)
    await vbox_type.poweroff(job, vm)
    assert (await vbox_type.state(vm)).state == "stopped"


# --- the page and its routes -------------------------------------------------------


async def test_machines_through_the_routes(client, fake_vbox):
    save = "/api/virtual-machines/save"
    resp = await client.post(save, headers=auth(), json={
        "name": "build", "type": "vbox_linux", "label": "The build VM", "role": "build", "values": {"vm": "debian13"}})
    assert resp.status_code == 200, resp.text
    assert yaml.safe_load(client.settings.virtual_machines_file.read_text())["build"]["role"] == "build"
    resp = await client.post(save, headers=auth(), json={
        "name": "build-2", "type": "vbox_linux", "values": {"vm": "old"}, "backup_vm": "build"})
    assert resp.status_code == 200, resp.text
    for body, message in [
        ({"name": "build", "type": "vbox_linux", "values": {"vm": "x"}}, "already exists"),
        ({"name": "x", "type": "nope", "values": {}}, "No type nope"),
        ({"name": "x", "type": "vbox_linux", "role": "tester", "values": {"vm": "a"}}, "role is build or test"),
        ({"name": "x", "type": "vbox_linux", "values": {}}, "names no VirtualBox VM"),
        ({"name": "x", "type": "vbox_linux", "values": {"vm": "a"}, "backup_vm": "ghost"}, "no virtual machine"),
        ({"name": "x", "type": "vbox_linux", "values": {"vm": "a"}, "backup_vm": "b", "backup_link": "ghost"},
         "No link ghost"),
    ]:
        resp = await client.post(save, headers=auth(), json=body)
        assert resp.status_code == 400 and message in resp.json()["error"], (body, resp.text)
    # only an admin
    assert (await client.post(save, headers=auth("dev"), json={"name": "y"})).status_code == 403
    assert (await client.post("/api/virtual-machines/build/start", headers=auth("dev"))).status_code == 403

    listed = {m["name"]: m for m in (await client.get("/api/virtual-machines", headers=auth())).json()["machines"]}
    assert listed["build"]["state"] == "stopped" and listed["build"]["describe"] == "VirtualBox VM debian13"
    assert listed["build"]["role"] == "build" and listed["build-2"]["role"] == ""
    assert listed["build-2"]["state"] == "running" and listed["build-2"]["backup"] == {"vm": "build"}, listed["build-2"]

    job = (await client.post("/api/virtual-machines/build/start", headers=auth())).json()["job"]
    data = await wait_job(client, job)
    assert data["status"] == "success", data
    listed = {m["name"]: m for m in (await client.get("/api/virtual-machines", headers=auth())).json()["machines"]}
    assert listed["build"]["ready"] is True
    job = (await client.post("/api/virtual-machines/build/restart", headers=auth())).json()["job"]
    assert (await wait_job(client, job))["status"] == "success"
    job = (await client.post("/api/virtual-machines/build/shutdown", headers=auth())).json()["job"]
    assert (await wait_job(client, job))["status"] == "success"
    assert (await client.post("/api/virtual-machines/build/explode", headers=auth())).status_code == 404

    page = await client.get("/vms", headers=auth())
    assert page.status_code == 200 and 'id="machine-dialog"' in page.text
    # its machines are listed under Objects, each with its page
    assert 'data-machine="build"' not in page.text and 'href="/objects/machine/build">build</a>' in page.text
    # both VirtualBox VMs are machines already: no "Add as machine" on their rows
    assert "<button type=\"button\" data-add-machine>" not in page.text
    listed = (await client.get("/objects/machine", headers=auth())).text
    assert "The build VM" in listed and 'id="object-new"' in listed and 'id="machine-dialog"' in listed
    assert 'href="/vms">VirtualBox: its VMs, templates and disks</a>' in listed
    page = (await client.get("/objects/machine/build", headers=auth())).text
    assert 'id="object-change"' in page and 'id="object-delete"' in page and 'id="machine-dialog"' in page
    assert '"role": "build"' in page and '"vm": "debian13"' in page and 'href="/vms"' not in page

    # the backup of another: not removed; renamed, the other follows
    resp = await client.post("/api/virtual-machines/build/delete", headers=auth())
    assert resp.status_code == 400 and "backup of build-2" in resp.json()["error"]
    resp = await client.post(save, headers=auth(), json={
        "original": "build", "name": "builder", "type": "vbox_linux", "values": {"vm": "debian13"}})
    assert resp.status_code == 200, resp.text
    stored = yaml.safe_load(client.settings.virtual_machines_file.read_text())
    assert stored["build-2"]["backup"] == {"vm": "builder"} and "build" not in stored
    assert (await client.post("/api/virtual-machines/build-2/delete", headers=auth())).status_code == 200
    assert (await client.post("/api/virtual-machines/builder/delete", headers=auth())).status_code == 200
    assert yaml.safe_load(client.settings.virtual_machines_file.read_text()) == {}


async def test_machines_kept_when_virtualbox_is_gone(client, monkeypatch):
    """A machines file and no VBoxManage: the page lists them, without the
    VirtualBox part, each saying why it cannot be used."""
    client.settings.virtual_machines_file.write_text(yaml.safe_dump({"build": {"type": "vbox_linux", "vm": "x"}}))
    monkeypatch.setattr(vbox, "VBOXMANAGE", "/nowhere/VBoxManage")
    page = await client.get("/vms", headers=auth())
    assert page.status_code == 200
    assert "not on the PATH" in (await client.get("/objects/machine/build", headers=auth())).text
    assert "template-dialog" not in page.text and "New VM from a template" not in page.text
    resp = await client.post("/api/virtual-machines/build/start", headers=auth())
    assert resp.status_code == 400 and "not on the PATH" in resp.json()["error"]
    plugins_page = await client.get("/plugins", headers=auth())
    assert "Types of virtual machine" in plugins_page.text and "vbox_linux" in plugins_page.text


# --- what they use: the Dashboard's rows -------------------------------------


def test_vbox_answers_of_the_load():
    # as VirtualBox 7.0.26 prints them
    text = ("Object          Metric                                   Values\n"
            "--------------- ---------------------------------------- --------------------------------------------\n"
            "host            CPU/Load/User                            13.56%\n"
            "OdooPLM 2.12 Compile CPU/Load/User                            0.29%, 0.23%, 0.20%\n"
            "OdooPLM 2.12 Compile CPU/Load/Kernel                          2.03%, 1.86%, 2.05%\n")
    assert vbox.parse_cpu_load(text) == 2.2
    assert vbox.parse_cpu_load(text, "OdooPLM 2.12 Compile") == 2.2
    assert vbox.parse_cpu_load("Object Metric Values\n---\n") is None
    assert vbox.parse_cpu_load("W11 CPU/Load/User                            \n") is None
    # the memory the VM takes on the host, as VirtualBox 7 prints it
    memory = text + ("host            RAM/Usage/Used                           30123456 kB\n"
                     "OdooPLM 2.12 Compile RAM/Usage/Used                           1101532 kB\n")
    assert vbox.parse_memory_used(memory) == 1101532 * 1024
    assert vbox.parse_memory_used(memory, "OdooPLM 2.12 Compile") == 1101532 * 1024
    assert vbox.parse_memory_used(text) is None and vbox.parse_cpu_load(memory) == 2.2
    assert vbox.parse_memory_used("W11 RAM/Usage/Used                           \n") is None
    stats = ('<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n<Statistics>\n'
             '<Counter c="1653706" unit="bytes" name="/Public/NetAdapter/0/BytesReceived"/>\n'
             '<Counter c="801081" unit="bytes" name="/Public/NetAdapter/0/BytesTransmitted"/>\n'
             '<Counter c="10" unit="bytes" name="/Public/NetAdapter/1/BytesReceived"/>\n'
             '<U32 val="0" unit="" name="/Public/NetAdapter/0/e1000"/>\n</Statistics>')
    assert vbox.parse_net_counters(stats) == (1653716, 801081)
    assert vbox.parse_net_counters("<Statistics>\n</Statistics>") is None


async def test_vbox_usage_and_disks(fake_vbox):
    vbox_type = TYPES["vbox_linux"]
    data = fake_vbox()
    data["disks"]["/vms/old/old.vmdk"]["on_disk"] = 4096
    fake_vbox(disks=data["disks"])
    running, stopped = _vm(vm="old"), _vm(vm="debian13")
    usage = await vbox_type.usage(running)
    assert (usage.cpu, usage.rx_bytes, usage.tx_bytes) == (3.8, 1000, 500)
    given = next(v["memory"] for v in fake_vbox()["vms"] if v["name"] == "old")
    assert (usage.memory, usage.memory_total) == (1101532 * 1024, given * 1048576)
    assert await vbox_type.usage(stopped) is None
    # a running VM whose metrics VirtualBox does not collect: collected from now on
    vms = fake_vbox()["vms"]
    next(v for v in vms if v["name"] == "old")["collected"] = False
    fake_vbox(vms=vms)
    assert await vbox_type.usage(running) is None
    assert next(v for v in fake_vbox()["vms"] if v["name"] == "old")["collected"] is True
    assert (await vbox_type.usage(running)).cpu == 3.8
    assert await vbox_type.disks(running) == [{
        "label": "old.vmdk", "title": "/vms/old/old.vmdk (VMDK): its file on the host against its size",
        "used": 4096 * 1048576, "total": 10240 * 1048576}]


class _Counting(GoodType):
    """A type whose machine runs while on is True, its counters growing."""

    def __init__(self):
        self.on, self.rx = True, 0

    async def usage(self, vm):
        if not self.on:
            return None
        self.rx += 10000
        return virtualmachines_usage(cpu=12.5, rx_bytes=self.rx, tx_bytes=None, memory=512 << 20, memory_total=2 << 30)

    async def disks(self, vm):
        return [{"label": "disk", "used": 1, "total": 2}]


def virtualmachines_usage(**kw):
    from omniacli.plugin_api import VmUsage
    return VmUsage(**kw)


async def test_the_sampler_makes_rates_and_gaps(monkeypatch):
    kind = _Counting()
    types = {"good": kind}
    vms = {"one": virtualmachines.parse_machine("one", {"type": "good"}, types),
           "lost": virtualmachines.parse_machine("lost", {"type": "gone"}, types)}
    sampler = virtualmachines.LoadSampler(lambda: vms, lambda: types)
    clock = iter([100.0, 102.0, 104.0, 106.0, 108.0, 110.0, 112.0, 114.0])
    sampler.clock = lambda: next(clock)
    await sampler.sample()
    await sampler.sample()
    first, second = sampler.series("one")
    assert first["cpu"] == 12.5 and first["rx"] is None and first["tx"] is None
    # memory as the machine's own: percent of what it was given, the bytes beside
    assert (first["mem"], first["mem_used"], first["mem_total"]) == (25.0, 512 << 20, 2 << 30)
    assert second["rx"] == 5000 and second["tx"] is None  # 10000 bytes in 2 s
    assert sampler.running == {"one": True}  # a machine without its type is not sampled
    assert sampler.disks["one"] == [{"label": "disk", "used": 1, "total": 2}]
    kind.on = False
    await sampler.sample()
    assert sampler.running["one"] is False and len(sampler.series("one")) == 2
    kind.on = True
    await sampler.sample()
    # after a gap the counters start again: no rate from before it
    assert sampler.series("one")[-1]["rx"] is None
    del vms["one"]
    await sampler.sample()
    assert sampler.series("one") == [] and "one" not in sampler.running


async def test_the_dashboard_shows_the_machines_load(client, fake_vbox):
    resp = await client.post("/api/virtual-machines/save", headers=auth(), json={
        "name": "build", "type": "vbox_linux", "label": "The build VM", "values": {"vm": "old"}})
    assert resp.status_code == 200, resp.text
    data = (await client.get("/api/virtual-machines/load", headers=auth())).json()
    assert data["machines"]["build"] == {"running": False, "points": [], "disks": [], "job": None} \
        and data["cores"] >= 1
    assert (await client.get("/api/virtual-machines/load", headers=auth("dev"))).status_code == 403
    page = (await client.get("/", headers=auth())).text
    assert 'id="vm-rows"' in page and 'data-vm="build"' in page and "The build VM" in page
    assert 'id="vm-rows"' not in (await client.get("/", headers=auth("dev"))).text


# --- commands ------------------------------------------------------------------


def test_commands_in_the_file():
    vm = virtualmachines.parse_machine("build", {"type": "vbox_linux", "vm": "x", "commands": {
        "build-client": {"script": "/root/build.sh", "args": "--release 'two words'", "label": "Build the client"},
        "list": {"script": "/bin/ls", "args": ["-l", 2], "timeout": 60},
        "short": "/root/short.sh"}}, TYPES)
    assert vm.commands["build-client"].args == ["--release", "two words"]
    assert vm.commands["list"].args == ["-l", "2"] and vm.commands["list"].timeout == 60
    assert vm.commands["short"].script == "/root/short.sh" and vm.commands["short"].timeout == 3600
    assert virtualmachines.to_dict(vm, TYPES["vbox_linux"])["commands"] == {
        "build-client": {"script": "/root/build.sh", "args": ["--release", "two words"], "label": "Build the client"},
        "list": {"script": "/bin/ls", "args": ["-l", "2"], "timeout": 60},
        "short": {"script": "/root/short.sh"}}
    for commands, message in [({"Bad Name": "/x"}, "lower case"), ({"a": {"args": "x"}}, "no script"),
                              ({"a": {"script": "/x", "timeout": 0}}, "timeout from 1"),
                              ({"a": {"script": "/x", "args": "'open"}}, "args"),
                              ({"a": {"script": "/x", "shell": True}}, "no key shell"), (["a"], "mapping of names")]:
        with pytest.raises(ConfigError, match=message):
            virtualmachines.parse_machine("build", {"type": "vbox_linux", "vm": "x", "commands": commands}, TYPES)


def test_guest_exit_codes():
    # as VirtualBox 7.0.26 gives them (a Windows guest: exit 3 -> 35, exit 1 -> 33, no such program -> 1)
    assert [vbox.guest_exit(c) for c in (0, 35, 33, 1)] == [0, 3, 1, None]


async def _shut_when_idle(fake_vbox, client=None):
    """The machine a command started, shut down once idle (_VM_IDLE_SHUTDOWN,
    short here); with client, until that job has ended too."""
    import asyncio
    for _ in range(300):
        if fake_vbox()["vms"][0]["state"] == "poweroff":
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError(f"still {fake_vbox()['vms'][0]['state']}")
    for _ in range(300):
        if client is None or not any(j["status"] in ("queued", "running") for j in
                                     (await client.get("/api/jobs", headers=auth())).json()["jobs"]):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the shutdown job did not end")


@pytest.fixture
def short_idle(monkeypatch):
    from omniacli import app as app_module
    monkeypatch.setattr(app_module, "_VM_IDLE_SHUTDOWN", 0.2)


async def test_commands_through_the_routes(client, fake_vbox, short_idle):
    data = fake_vbox()
    vm = data["vms"][0]  # debian13, stopped
    vm.update(guest_user="builder", root_password="s3cret", scripts={
        "/home/builder/build.sh": {"output": "compiling\ndone"},
        "/home/builder/broken.sh": {"output": "it broke", "exit": 3}})
    fake_vbox(vms=data["vms"])
    save = "/api/virtual-machines/save"
    resp = await client.post(save, headers=auth(), json={
        "name": "build", "type": "vbox_linux", "values": {"vm": "debian13"},
        "commands": {"build": {"script": "/home/builder/build.sh", "args": "--release 'a b'", "label": "Build"},
                     "broken": {"script": "/home/builder/broken.sh"}}})
    assert resp.status_code == 200, resp.text
    # no account yet: the command fails saying so, and the VM it started is shut down again
    job = (await client.post("/api/virtual-machines/build/run/build", headers=auth())).json()["job"]
    data = await wait_job(client, job)
    assert data["status"] == "failed" and "no account of the VM is saved" in data["error"]
    await _shut_when_idle(fake_vbox, client)
    # the account from the form, kept with the VMs' passwords (0600)
    resp = await client.post(save, headers=auth(), json={
        "original": "build", "name": "build", "type": "vbox_linux", "values": {"vm": "debian13"},
        "guest_user": "builder", "guest_password": "s3cret",
        "commands": {"build": {"script": "/home/builder/build.sh", "args": "--release 'a b'", "label": "Build"},
                     "broken": {"script": "/home/builder/broken.sh"}}})
    assert resp.status_code == 200, resp.text
    passwords = yaml.safe_load(client.settings.vm_passwords_file.read_text())
    assert passwords["26b4f8bc-ec48-403b-aa2a-40159342cdae"] == {"name": "build", "user": "builder", "password": "s3cret"}
    assert client.settings.vm_passwords_file.stat().st_mode & 0o777 == 0o600
    listed = {m["name"]: m for m in (await client.get("/api/virtual-machines", headers=auth())).json()["machines"]}
    assert listed["build"]["account"] == "builder"
    assert [c["name"] for c in listed["build"]["commands"]] == ["broken", "build"]

    job = (await client.post("/api/virtual-machines/build/run/build", headers=auth())).json()["job"]
    data = await wait_job(client, job)
    assert data["status"] == "success", data
    log = "\n".join(data["lines"])
    assert "starting it" in log and "compiling" in log and "build stays running: shut down at" in log
    assert fake_vbox()["vms"][0]["ran"][-1] == ["/home/builder/build.sh", "--release", "a b"]
    await _shut_when_idle(fake_vbox)
    assert (await client.get(f"/api/jobs/{job}", headers=auth())).json()["title"] == "Build on build"

    job = (await client.post("/api/virtual-machines/build/run/broken", headers=auth())).json()["job"]
    data = await wait_job(client, job)
    assert data["status"] == "failed" and data["error"] == "/home/builder/broken.sh exited with 3 on build"

    # a running VM stays running after the command
    await client.post("/api/virtual-machines/build/start", headers=auth())
    for _ in range(100):
        if fake_vbox()["vms"][0]["state"] == "running":
            break
        await __import__("asyncio").sleep(0.02)
    resp = await client.post("/api/virtual-machines/build/script", headers=auth(),
                             json={"script": "/home/builder/build.sh", "args": "once", "timeout": 60})
    data = await wait_job(client, resp.json()["job"])
    assert data["status"] == "success" and fake_vbox()["vms"][0]["state"] == "running"
    assert fake_vbox()["vms"][0]["ran"][-1] == ["/home/builder/build.sh", "once"]

    assert (await client.post("/api/virtual-machines/build/run/nope", headers=auth())).status_code == 404
    resp = await client.post("/api/virtual-machines/build/script", headers=auth(), json={"script": ""})
    assert resp.status_code == 400 and "no script" in resp.json()["error"]
    assert (await client.post("/api/virtual-machines/build/run/build", headers=auth("dev"))).status_code == 403
    page = (await client.get("/objects/machine/build", headers=auth())).text
    assert 'data-object-action="run"' in page and "<label>Commands as</label><span>builder</span>" in page


async def test_shutdown_waits_until_it_ran_long_enough(client, fake_vbox):
    import datetime
    data = fake_vbox()
    vm = data["vms"][0]
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
    vm.update(state="running", booted=True, since=since.strftime("%Y-%m-%dT%H:%M:%S.000000000"))
    fake_vbox(vms=data["vms"])
    resp = await client.post("/api/virtual-machines/save", headers=auth(), json={
        "name": "build", "type": "vbox_linux", "values": {"vm": "debian13", "shutdown": "poweroff", "settle": 3}})
    assert resp.status_code == 200, resp.text
    start = __import__("time").monotonic()
    job = (await client.post("/api/virtual-machines/build/shutdown", headers=auth())).json()["job"]
    data = await wait_job(client, job)
    assert data["status"] == "success", data
    # started 1-2 s ago (VMStateChangeTime has whole seconds here): it waits the rest of the 3 s
    assert __import__("time").monotonic() - start >= 0.9
    assert any(__import__("re").search(r"waiting [12] s more before shutting it down", line) for line in data["lines"])
    # Power off is asked for at once: no wait
    vm = fake_vbox()["vms"][0]
    vm.update(state="running", since=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0"))
    fake_vbox(vms=fake_vbox()["vms"][:0] + [vm] + fake_vbox()["vms"][1:])
    data = await wait_job(client, (await client.post("/api/virtual-machines/build/poweroff", headers=auth())).json()["job"])
    assert data["status"] == "success" and not any("waiting" in line for line in data["lines"])
    assert "settle from 0 to 3600" in virtualmachines.parse_machine(
        "b", {"type": "vbox_linux", "vm": "x", "settle": -1}, TYPES).error
    assert vbox.state_time("2026-12-12T18:53:57.287000000") == datetime.datetime(
        2026, 12, 12, 18, 53, 57, tzinfo=datetime.timezone.utc)
    assert vbox.state_time("") is None


# --- the MCP tools -------------------------------------------------------------


async def test_machines_through_mcp(client, fake_vbox, short_idle):
    pytest.importorskip("mcp")  # the SDK needs Python 3.10
    import json

    from .test_vbox import ADMIN_TOKEN, DEV_TOKEN

    def headers(token):
        return {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json"}

    async def rpc(token, method, params):
        resp = await client.post("/mcp", headers=headers(token), content=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
        assert resp.status_code == 200, resp.text
        return resp.json()["result"]

    async def call(tool, token=ADMIN_TOKEN, **arguments):
        result = await rpc(token, "tools/call", {"name": tool, "arguments": arguments})
        if result.get("isError"):
            return {"error": result["content"][0]["text"]}
        if "structuredContent" in result:
            content = result["structuredContent"]
            return content.get("result", content) if set(content) == {"result"} else content
        return json.loads(result["content"][0]["text"])

    data = fake_vbox()
    data["vms"][0].update(root_password="s3cret", scripts={"/root/build.sh": {"output": "built"},
                                                           "/root/broken.sh": {"exit": 2}})
    fake_vbox(vms=data["vms"])
    resp = await client.post("/api/virtual-machines/save", headers=auth(), json={
        "name": "build", "type": "vbox_linux", "values": {"vm": "debian13", "settle": 0},
        "guest_user": "root", "guest_password": "s3cret",
        "commands": {"build": {"script": "/root/build.sh", "args": "--all", "label": "Build"}}})
    assert resp.status_code == 200, resp.text

    # the MCP session manager runs in the app's lifespan, in a task of its own (as test_app's client)
    import asyncio
    started, stop = asyncio.Event(), asyncio.Event()

    async def lifespan():
        async with client.app.router.lifespan_context(client.app):
            started.set()
            await stop.wait()
    task = asyncio.create_task(lifespan())
    await asyncio.wait({task, asyncio.ensure_future(started.wait())}, return_when=asyncio.FIRST_COMPLETED)
    try:
        await _machines_through_mcp(call, rpc, fake_vbox)
    finally:
        stop.set()
        await task


async def _machines_through_mcp(call, rpc, fake_vbox):
    from .test_vbox import ADMIN_TOKEN, DEV_TOKEN

    machine_tools = {"list_machines", "machine_action", "run_machine_command", "run_machine_script"}
    admin_tools = {t["name"] for t in (await rpc(ADMIN_TOKEN, "tools/list", {}))["tools"]}
    dev_tools = {t["name"] for t in (await rpc(DEV_TOKEN, "tools/list", {}))["tools"]}
    assert machine_tools <= admin_tools and not machine_tools & dev_tools
    assert "role admin" in (await call("list_machines", token=DEV_TOKEN))["error"]

    listed = await call("list_machines")
    assert [(m["name"], m["state"], m["account"]) for m in listed] == [("build", "stopped", "root")]
    assert listed[0]["commands"][0]["name"] == "build"

    job = await call("run_machine_command", machine="build", command="build", wait_seconds=30)
    assert job["status"] == "success", job
    assert "built" in "\n".join(job["log"]) and job["title"] == "Build on build"
    assert job["source"] == "mcp: vm-admin"
    assert fake_vbox()["vms"][0]["ran"][-1] == ["/root/build.sh", "--all"]
    await _shut_when_idle(fake_vbox)

    job = await call("run_machine_script", machine="build", script="/root/broken.sh", args="x 'y z'",
                     wait_seconds=30)
    assert job["status"] == "failed" and job["error"] == "/root/broken.sh exited with 2 on build"
    assert fake_vbox()["vms"][0]["ran"][-1] == ["/root/broken.sh", "x", "y z"]

    job = await call("machine_action", machine="build", action="start", wait_seconds=30)
    assert job["status"] == "success" and fake_vbox()["vms"][0]["state"] == "running"
    job = await call("machine_action", machine="build", action="poweroff", wait_seconds=30)
    assert job["status"] == "success" and fake_vbox()["vms"][0]["state"] == "poweroff"

    assert "has no command nope (it has: build)" in (await call("run_machine_command", machine="build",
                                                                command="nope"))["error"]
    assert "No virtual machine ghost" in (await call("machine_action", machine="ghost", action="start"))["error"]
    assert "No action fly" in (await call("machine_action", machine="build", action="fly"))["error"]
    assert "no script" in (await call("run_machine_script", machine="build", script=""))["error"]


# --- omniacli machine (machinecli.py) --------------------------------------------


async def test_machine_command_line(client, fake_vbox, monkeypatch, tmp_path):
    import argparse
    import asyncio
    import io

    import httpx

    from omniacli import cli, machinecli

    from .test_vbox import DEV_TOKEN, RELEASE_TOKEN

    data = fake_vbox()
    data["vms"][0].update(root_password="s3cret", scripts={"/root/build.sh": {"output": "compiled"},
                                                           "/root/broken.sh": {"output": "oops", "exit": 4}})
    fake_vbox(vms=data["vms"])
    resp = await client.post("/api/virtual-machines/save", headers=auth(), json={
        "name": "build", "type": "vbox_linux", "values": {"vm": "debian13", "settle": 0},
        "guest_user": "root", "guest_password": "s3cret",
        "commands": {"build": {"script": "/root/build.sh", "args": "--release"},
                     "broken": {"script": "/root/broken.sh"}}})
    assert resp.status_code == 200, resp.text

    def parse(*argv):
        parser = argparse.ArgumentParser()
        machinecli.add_parser(parser.add_subparsers(dest="command"))
        return parser.parse_args(["machine", *argv])

    async def omniacli(*argv, token=RELEASE_TOKEN, stop=None):
        out, err = io.StringIO(), io.StringIO()
        async with httpx.AsyncClient(transport=client._transport, base_url="http://omniacli.test",
                                     headers={"Authorization": f"Bearer {token}"}) as c:
            monkeypatch.setattr(machinecli, "POLL_EVERY", 0.02)
            code = await machinecli.run(c, parse(*argv), out, err, stop)
        return code, out.getvalue(), err.getvalue()

    code, out, _ = await omniacli("list")
    assert code == 0 and out == "build\tstopped\tbroken, build\n"

    # --wait: the log as it comes, the job's result as exit code
    code, out, err = await omniacli("run", "build", "build", "--wait")
    assert code == 0 and err == "", err
    # it returns at once: the machine stays running until it is idle
    assert "starting it" in out and "compiled" in out and "build stays running: shut down at" in out
    assert fake_vbox()["vms"][0]["ran"][-1] == ["/root/build.sh", "--release"]
    jobs = (await client.get("/api/jobs", headers=auth())).json()["jobs"]
    assert jobs[0]["source"] == "manual: link release"

    code, out, err = await omniacli("run", "build", "broken", "--wait")
    assert code == 1 and "oops" in out and "failed: /root/broken.sh exited with 4 on build" in err

    # a program by its path, once: a build step the script wrote itself
    code, out, err = await omniacli("script", "--timeout", "120", "--label", "api client", "--wait",
                                    "build", "/root/build.sh", "--", "-x", "two words")
    assert code == 0 and "compiled" in out, (out, err)
    assert fake_vbox()["vms"][0]["ran"][-1] == ["/root/build.sh", "-x", "two words"]
    jobs = (await client.get("/api/jobs", headers=auth())).json()["jobs"]
    assert jobs[0]["title"] == "api client on build"
    code, out, err = await omniacli("script", "build", "/root/broken.sh", "--wait")
    assert code == 1 and "failed: /root/broken.sh exited with 4 on build" in err
    code, _, err = await omniacli("script", "build", "/root/build.sh", "--timeout", "0", "--wait")
    assert code == 2 and "timeout from 1 to" in err

    # without --wait: the job's id, at once
    code, out, _ = await omniacli("action", "build", "start")
    assert code == 0
    assert (await wait_job(client, out.strip()))["status"] == "success"

    # Ctrl-C: the job is stopped there (a command that takes 30 s)
    await client.post("/api/virtual-machines/save", headers=auth(), json={
        "original": "build", "name": "build", "type": "vbox_linux", "values": {"vm": "debian13", "settle": 0},
        "commands": {"slow": {"script": "/bin/sleep", "args": "30"}}})
    monkeypatch.setattr(
        "omniacli.vboxtype.VBoxLinux.run_command",
        lambda self, job, vm, host, script, args, timeout: asyncio.sleep(30))
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.3, stop.set)
    code, out, err = await omniacli("run", "build", "slow", "--wait", stop=stop)
    assert code == 130 and "asking OmniaCLI to stop the job" in out and "stopped" in err, (out, err)

    # refused: no such command, a developer's link, a wrong token, no token
    code, _, err = await omniacli("run", "build", "nope", "--wait")
    assert code == 2 and "build has no command nope (it has: slow)" in err
    code, _, err = await omniacli("list", token=DEV_TOKEN + "-link")
    assert code == 2 and "the link's role must be admin" in err
    code, _, err = await omniacli("list", token="wrong")
    assert code == 2 and "the token is refused" in err
    monkeypatch.delenv("OMNIACLI_TOKEN", raising=False)
    monkeypatch.delenv("OMNIACLI_TOKEN_FILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.main(["machine", "list"]) == 2
    (tmp_path / "token").write_text("")
    with pytest.raises(machinecli.Refused, match="no token"):
        machinecli.token_from(str(tmp_path / "token"))
    # where else the token is read: OMNIACLI_TOKEN_FILE, then the build scripts' file
    (tmp_path / ".omniacli-build-token").write_text("from-home\n")
    assert machinecli.token_from("") == "from-home"
    (tmp_path / "token").write_text("from-env-file\n")
    monkeypatch.setenv("OMNIACLI_TOKEN_FILE", str(tmp_path / "token"))
    assert machinecli.token_from("") == "from-env-file"
    monkeypatch.setenv("OMNIACLI_TOKEN", "from-env")
    assert machinecli.token_from("") == "from-env"


# --- a command sent to the backup machine on a linked OmniaCLI ------------------


@pytest.fixture
async def linked(fake_vbox, tmp_path, monkeypatch):
    """here: the machine build (VM debian13), its backup build2 on the linked
    OmniaCLI office (there, the same fake VM); /root/slow.sh takes 30 s."""
    import asyncio

    import httpx

    from omniacli import linkcopy
    from omniacli.app import create_app
    from omniacli.auth import hash_token
    from omniacli.config import parse_settings

    from .conftest import USER_HASH, BasicAsSession

    monkeypatch.setattr(linkcopy, "POLL_EVERY", 0.02)
    data = fake_vbox()
    data["vms"][0].update(root_password="s3cret", scripts={"/root/build.sh": {"output": "compiled"}})
    fake_vbox(vms=data["vms"])
    original = VBoxLinux.run_command

    async def run_command(self, job, vm, host, script, args, timeout):
        if script == "/root/slow.sh":
            job.log("slow: started")
            await asyncio.sleep(30)
        return await original(self, job, vm, host, script, args, timeout)
    monkeypatch.setattr(VBoxLinux, "run_command", run_command)

    def settings_of(name, auth_extra):
        conf = tmp_path / name
        conf.mkdir()
        return conf, parse_settings({"auth": {"users": {"admin": USER_HASH}, **auth_extra},
                                     "backup_dir": str(tmp_path / f"{name}-backups"),
                                     "jobs_dir": str(conf / "jobs"), "servers_file": "servers.yaml"}, base_dir=conf)
    _, there_settings = settings_of("there", {"links": {"office": {"token": hash_token("office-token"),
                                                                  "role": "admin"}}})
    conf, here_settings = settings_of("here", {})
    (conf / "links.yaml").write_text(yaml.safe_dump({"links": {"office": {"url": "http://there.test",
                                                                          "token": "office-token"}}}))
    here_settings = parse_settings({"auth": {"users": {"admin": USER_HASH}},
                                    "backup_dir": str(tmp_path / "here-backups"), "jobs_dir": str(conf / "jobs"),
                                    "servers_file": "servers.yaml"}, base_dir=conf)
    there_app = create_app(there_settings)
    here_app = create_app(here_settings, link_transport=httpx.ASGITransport(app=there_app))
    commands = {"build": {"script": "/root/build.sh", "label": "Build"}, "slow": {"script": "/root/slow.sh"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(there_app)),
                                 base_url="http://there.test") as there, \
            httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(here_app)),
                              base_url="http://omniacli.test") as here:
        for client, name, backup in ((there, "build2", None),
                                     (here, "build", {"backup_vm": "build2", "backup_link": "office"})):
            resp = await client.post("/api/virtual-machines/save", headers=auth() | {
                "Origin": str(client.base_url)}, json={
                "name": name, "type": "vbox_linux", "values": {"vm": "debian13", "settle": 0},
                "guest_user": "root", "guest_password": "s3cret", "commands": commands,
                **(backup or {})})
            assert resp.status_code == 200, resp.text
        here.settings, there.settings = here_settings, there_settings
        yield here, there


async def _job(client, job_id, until=("success", "failed", "stopped", "interrupted")):
    import asyncio
    for _ in range(600):
        data = (await client.get(f"/api/jobs/{job_id}", headers=auth() | {"Origin": str(client.base_url)})).json()
        if data["status"] in until:
            return data
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} did not reach {until}")


async def _post(client, path):
    resp = await client.post(path, headers=auth() | {"Origin": str(client.base_url)})
    assert resp.status_code in (200, 303), resp.text
    return resp


async def test_a_busy_machine_sends_the_command_to_its_linked_backup(linked):
    here, there = linked
    slow = (await _post(here, "/api/virtual-machines/build/run/slow")).json()["job"]
    await _job(here, slow, until=("running",))
    job = (await _post(here, "/api/virtual-machines/build/run/build")).json()["job"]
    data = await _job(here, job)
    assert data["status"] == "success", data
    assert data["title"] == "Build on build2 on office (backup of build)"
    log = "\n".join(data["lines"])
    assert f"build is busy with the job {slow}: its backup build2 on office runs build" in log
    assert "office: " in log and "compiled" in log
    remote = data["result"]["backup"]
    assert remote["link"] == "office" and remote["vm"] == "build2"
    there_job = await _job(there, remote["job"])
    assert there_job["status"] == "success" and there_job["title"] == "Build on build2"
    assert there_job["source"] == "manual: link office (admin)"

    # the backup busy too: the command waits here
    there_slow = (await _post(there, "/api/virtual-machines/build2/run/slow")).json()["job"]
    await _job(there, there_slow, until=("running",))
    job = (await _post(here, "/api/virtual-machines/build/run/build")).json()["job"]
    await _job(here, job, until=("queued", "running"))
    assert (await here.get(f"/api/jobs/{job}", headers=auth())).json()["title"] == "Build on build"
    for client, j in ((here, slow), (there, there_slow)):
        await _post(client, f"/jobs/{j}/stop")
    data = await _job(here, job)
    assert data["status"] == "success", data
    assert any("build is busy, and its backup cannot take it now (build2 on office is busy too): waiting here"
               in line for line in data["lines"])


async def test_a_machine_that_cannot_start_sends_the_command_to_its_backup(linked, fake_vbox):
    here, there = linked
    # its VM gone: the start fails, the command was not run, the backup runs it
    machines = yaml.safe_load(here.settings.virtual_machines_file.read_text())
    machines["build"]["vm"] = "ghost"
    here.settings.virtual_machines_file.write_text(yaml.safe_dump(machines))
    data = await _job(here, (await _post(here, "/api/virtual-machines/build/run/build")).json()["job"])
    assert data["status"] == "success", (data["error"], data["lines"])
    log = "\n".join(data["lines"])
    assert "FAILED here: build is missing: no VirtualBox VM ghost" in log
    assert "build could not take it: its backup build2 on office runs build" in log and "compiled" in log

    # settings its type refuses: straight to the backup
    machines["build"]["shutdown"] = "never"
    here.settings.virtual_machines_file.write_text(yaml.safe_dump(machines))
    data = await _job(here, (await _post(here, "/api/virtual-machines/build/run/build")).json()["job"])
    assert data["status"] == "success" and data["title"] == "Build on build2 on office (backup of build)"
    assert "build: shutdown is acpi or poweroff" in "\n".join(data["lines"])

    # stopped here: stopped there too
    job = (await _post(here, "/api/virtual-machines/build/run/slow")).json()["job"]
    for _ in range(300):
        data = (await here.get(f"/api/jobs/{job}", headers=auth())).json()
        if any("slow: started" in line for line in data["lines"]):
            break
        await __import__("asyncio").sleep(0.02)
    await _post(here, f"/jobs/{job}/stop")
    data = await _job(here, job)
    assert data["status"] == "stopped" and any("stop asked there" in line for line in data["lines"]), data
    there_job = await _job(there, data["result"]["backup"]["job"])
    assert there_job["status"] == "stopped" and there_job["error"] == "stopped by link office (admin)"

    # a command the backup asked by a linked OmniaCLI never goes on to a backup of its own
    resp = await here.post("/api/virtual-machines/build/run/build?backup=0", headers=auth() | {
        "Origin": "http://omniacli.test"})
    assert resp.status_code == 400 and "shutdown is acpi or poweroff" in resp.json()["error"]


# --- a command sent to the backup machine on this OmniaCLI ----------------------


async def test_a_busy_machine_sends_the_command_to_its_backup_here(client, fake_vbox, monkeypatch):
    """build (VM debian13) and its backup build2 (VM old), on this OmniaCLI."""
    import asyncio

    data = fake_vbox()
    for vm in data["vms"]:
        vm.update(root_password="s3cret", scripts={"/root/build.sh": {"output": "compiled"},
                                                   "/root/build2.sh": {"output": "compiled by the backup"}})
    data["vms"][1].update(state="poweroff")
    fake_vbox(vms=data["vms"])
    original = VBoxLinux.run_command

    async def run_command(self, job, vm, host, script, args, timeout):
        if script == "/root/slow.sh":
            job.log("slow: started")
            await asyncio.sleep(30)
        return await original(self, job, vm, host, script, args, timeout)
    monkeypatch.setattr(VBoxLinux, "run_command", run_command)

    async def save(name, vm, script, **extra):
        resp = await client.post("/api/virtual-machines/save", headers=auth(), json={
            "name": name, "type": "vbox_linux", "values": {"vm": vm, "settle": 0},
            "guest_user": "root", "guest_password": "s3cret", **extra,
            "commands": {"build": {"script": script, "label": "Build"}, "slow": {"script": "/root/slow.sh"}}})
        assert resp.status_code == 200, resp.text
    await save("build2", "old", "/root/build2.sh")
    await save("build", "debian13", "/root/build.sh", backup_vm="build2")

    async def run(name, command):
        resp = await client.post(f"/api/virtual-machines/{name}/run/{command}", headers=auth())
        assert resp.status_code == 200, resp.text
        return resp.json()["job"]

    async def running(job_id):
        for _ in range(300):
            data = (await client.get(f"/api/jobs/{job_id}", headers=auth())).json()
            if any("slow: started" in line for line in data["lines"]):
                return
            await asyncio.sleep(0.02)
        raise AssertionError("not started")

    # busy: the backup runs its own definition of the command
    slow = await run("build", "slow")
    await running(slow)
    data = await wait_job(client, await run("build", "build"))
    assert data["status"] == "success", data
    assert data["title"] == "Build on build2 (backup of build)"
    assert data["instances"] == ["vm/build2", "vms/old"]
    assert f"build is busy with the job {slow}: its backup build2 runs build" in "\n".join(data["lines"])
    assert fake_vbox()["vms"][1]["ran"][-1] == ["/root/build2.sh"]

    # the backup busy too: it waits for the machine
    slow2 = await run("build2", "slow")
    await running(slow2)
    job = await run("build", "build")
    assert (await client.get(f"/api/jobs/{job}", headers=auth())).json()["title"] == "Build on build"
    for j in (slow, slow2):
        await client.post(f"/jobs/{j}/stop", headers=auth())
    data = await wait_job(client, job)
    assert data["status"] == "success"
    assert any("its backup cannot take it now (build2 is busy too): waiting here" in line for line in data["lines"])

    # its VM gone: the start fails, the backup takes it in the same job
    machines = yaml.safe_load(client.settings.virtual_machines_file.read_text())
    machines["build"]["vm"] = "ghost"
    client.settings.virtual_machines_file.write_text(yaml.safe_dump(machines))
    data = await wait_job(client, await run("build", "build"))
    assert data["status"] == "success", data
    log = "\n".join(data["lines"])
    assert "FAILED here: build is missing" in log and "build could not take it: its backup build2 runs build" in log
    assert "vm/build2" in data["instances"]

    # ... but not when the backup is busy: no waiting on it while holding the machine
    slow2 = await run("build2", "slow")
    await running(slow2)
    data = await wait_job(client, await run("build", "build"))
    assert data["status"] == "failed" and data["error"] == "build could not take it, and build2 is busy too"
    await client.post(f"/jobs/{slow2}/stop", headers=auth())

    # settings its type refuses, and a backup without the command: refused at once
    machines["build"]["shutdown"] = "never"
    machines["build2"]["commands"] = {"other": "/root/build2.sh"}
    client.settings.virtual_machines_file.write_text(yaml.safe_dump(machines))
    resp = await client.post("/api/virtual-machines/build/run/build", headers=auth())
    assert resp.status_code == 400 and "its backup: build2 has no command build" in resp.json()["error"]


# --- shared spaces (vmshares.py) ------------------------------------------------


def test_shares_file(tmp_path):
    from omniacli import vmshares

    path = tmp_path / "vm_shares.yaml"
    config = vmshares.load(path)
    assert config.folder == tmp_path / "vm_shares" and config.shares == {}
    path.write_text(yaml.safe_dump({"folder": "/data/shares", "shares": {
        "scripts": {"scope": "linked", "letter": "s:", "links": ["office", "office"], "label": "Scripts"},
        "output": {"letter": "T"}}}))
    config = vmshares.load(path)
    assert config.path("scripts") == Path("/data/shares/scripts")
    assert config.shares["scripts"].to_dict() == {"scope": "linked", "label": "Scripts", "letter": "S", "links": ["office"]}
    assert config.shares["output"].to_dict() == {"scope": "local", "letter": "T"}
    vmshares.save(path, config)
    assert vmshares.load(path).shares == config.shares
    assert [s.name for s, _ in vmshares.of_machine("m", None, config)] == ["output", "scripts"]
    assert [s.name for s, _ in vmshares.of_machine("m", ["scripts", "gone"], config)] == ["scripts"]
    for data, message in [({"shares": {"Bad": {}}}, "lower case"), ({"shares": {"a": {"scope": "all"}}}, "local or linked"),
                          ({"shares": {"a": {"letter": "C"}}}, "D to Z"),
                          ({"shares": {"a": {"letter": "S"}, "b": {"letter": "S"}}}, "both take S:"),
                          ({"folder": "relative"}, "absolute"), ({"shares": {"a": {"nope": 1}}}, "no key nope")]:
        path.write_text(yaml.safe_dump(data))
        with pytest.raises(ConfigError, match=message):
            vmshares.load(path)


def test_shared_folders_in_showvminfo():
    text = "\n".join([
        "Shared folders:", "",
        "Name: 'share', Host path: '/home/u/share' (machine mapping), writable, auto-mount",
        "Name: 'omniacli-scripts', Host path: '/data/shares/scripts' (machine mapping), writable, auto-mount, "
        "mount-point: 'S:'",
        "Name: 'omnitest', Host path: '/tmp/x' (transient mapping), readonly"])
    assert vbox.parse_shared_folders(text) == [
        {"name": "share", "path": "/home/u/share", "kind": "machine", "automount": True, "mount_point": "",
         "readonly": False},
        {"name": "omniacli-scripts", "path": "/data/shares/scripts", "kind": "machine", "readonly": False,
         "automount": True, "mount_point": "S:"},
        {"name": "omnitest", "path": "/tmp/x", "kind": "transient", "readonly": True, "automount": False, "mount_point": ""}]


async def test_shared_spaces_reach_the_machines(client, fake_vbox, tmp_path):
    data = fake_vbox()
    # the VM already has folders of its own: one on X:, one the guest gives Z: (the highest free)
    data["vms"][0].update(root_password="s3cret", shared_folders=[
        {"name": "share", "path": "/home/u/share", "automount": True},
        {"name": "work", "path": "/home/u/work", "automount": True, "mount_point": "X:"},
        {"name": "manual", "path": "/home/u/manual"}])
    fake_vbox(vms=data["vms"])
    for name, vm in (("build", "debian13"), ("other", "old")):
        resp = await client.post("/api/virtual-machines/save", headers=auth(), json={
            "name": name, "type": "vbox_linux", "values": {"vm": vm, "settle": 0}})
        assert resp.status_code == 200, resp.text

    async def share(**body):
        body = {"machines": {"build": "write"}, **body} if "folder" not in body and "original" not in body else body
        return await client.post("/api/vm-shares/save", headers=auth(), json=body)
    folder = tmp_path / "shares"
    assert (await share(folder=str(folder))).status_code == 200
    assert (await share(name="scripts", scope="linked", letter="S", links=["nope"])).json()["error"] == "No link nope"
    assert (await share(name="scripts", scope="local", letter="S", label="Scripts")).status_code == 200
    assert (folder / "scripts").is_dir()
    assert "both take S:" in (await share(name="out", letter="S")).json()["error"]
    assert (await share(name="out", letter="Z")).status_code == 200
    assert (await share(name="xs", letter="X")).status_code == 200
    assert "only while there is no share" in (await share(folder=str(tmp_path / "elsewhere"))).json()["error"]

    # who sees what is each space's: a machine reads, or writes, on a letter of its own
    assert (await share(original="scripts", name="scripts", machines={
        "build": "write", "other": {"access": "read", "letter": "T"}})).status_code == 200
    assert "No virtual machine ghost" in (await share(name="logs", machines={"ghost": "read"})).json()["error"]
    assert "both take T: on other" in (await share(name="logs", letter="T", machines={"other": "read"})).json()["error"]
    assert (await share(name="nobody", machines={})).status_code == 200
    assert (await share(name="logs", machines={"build": "write", "other": "write"})).status_code == 200
    listed = (await client.get("/api/vm-shares", headers=auth())).json()
    assert {s["name"]: s["machines"] for s in listed["shares"]} == {
        "logs": ["build", "other"], "nobody": [], "out": ["build"], "scripts": ["build", "other"], "xs": ["build"]}

    # the start attaches them; Z: is the VM's own: out gets no letter
    job = (await client.post("/api/virtual-machines/build/start", headers=auth())).json()["job"]
    data = await wait_job(client, job)
    assert data["status"] == "success", data
    folders = {f["name"]: f for f in fake_vbox()["vms"][0]["shared_folders"]}
    assert folders["omniacli-scripts"]["mount_point"] == "S:" and folders["omniacli-scripts"]["path"] == str(folder / "scripts")
    assert folders["omniacli-out"]["mount_point"] == "" and not folders["omniacli-out"]["automount"]
    assert not folders["omniacli-logs"]["automount"] and not folders["share"].get("mount_point")
    assert set(folders) == {"share", "work", "manual", "omniacli-scripts", "omniacli-out", "omniacli-logs", "omniacli-xs"}
    log = "\n".join(data["lines"])
    assert "Shared space scripts on build: S: and \\\\vboxsvr\\omniacli-scripts" in log
    assert "WARNING: X: is taken on build by its shared folder work:" in log
    assert "WARNING: Z: is taken on build by the guest's letters for its shared folders share" in log
    page = (await client.get("/objects/machine/build", headers=auth())).text
    assert "logs, out (Z:), scripts (S:), xs (X:)" in page
    assert "logs, scripts (T:), read only" in (await client.get("/objects/machine/other", headers=auth())).text

    # renamed, a letter changed, one removed: at the next start
    await client.post("/api/virtual-machines/build/poweroff", headers=auth())
    for _ in range(100):
        if fake_vbox()["vms"][0]["state"] == "poweroff":
            break
        await __import__("asyncio").sleep(0.02)
    (folder / "scripts" / "build.bat").write_text("echo hi")
    assert (await share(original="scripts", name="tools", letter="R")).status_code == 200
    assert (folder / "tools" / "build.bat").exists() and not (folder / "scripts").exists()
    kept = yaml.safe_load(client.settings.vm_shares_file.read_text())["shares"]["tools"]
    assert kept["machines"] == {"build": {"access": "write"}, "other": {"access": "read", "letter": "T"}}
    resp = await client.post("/api/vm-shares/logs/delete", headers=auth())
    assert resp.json()["kept"] == str(folder / "logs") and (folder / "logs").is_dir()
    data = await wait_job(client, (await client.post("/api/virtual-machines/build/start", headers=auth())).json()["job"])
    assert data["status"] == "success", data
    folders = {f["name"]: f for f in fake_vbox()["vms"][0]["shared_folders"]}
    assert set(folders) == {"share", "work", "manual", "omniacli-tools", "omniacli-out", "omniacli-xs"}
    assert folders["omniacli-tools"]["mount_point"] == "R:"
    assert "Shared space logs taken off build" in "\n".join(data["lines"])


def test_share_files(tmp_path):
    from omniacli import sharefiles
    from omniacli.sharefiles import FileRefused

    root, outside = tmp_path / "space", tmp_path / "outside"
    (root / "scripts").mkdir(parents=True)
    outside.mkdir()
    (outside / "far.txt").write_text("far")
    (root / "to-outside").symlink_to(outside)
    (root / "gone").symlink_to(tmp_path / "nothing")
    (root / "scripts" / "build.bat").write_bytes("echo città\r\nexit 0\r\n".encode("cp1252"))
    listed = {e["name"]: e for e in sharefiles.list_dir(root, "")}
    assert [e["name"] for e in sharefiles.list_dir(root, "")] == ["scripts", "to-outside", "gone"]
    assert listed["to-outside"]["kind"] == "dir" and listed["to-outside"]["link"] == str(outside)
    assert listed["gone"]["broken"] and listed["gone"]["link"] == str(tmp_path / "nothing")
    # links are followed: what an admin put there
    assert [e["name"] for e in sharefiles.list_dir(root, "to-outside")] == ["far.txt"]
    for bad in ("..", "scripts/../..", "a//b", "./x"):
        with pytest.raises(FileRefused):
            sharefiles.resolve(root, bad)

    text = sharefiles.read_text(root, "scripts/build.bat")
    assert text == {"text": "echo città\nexit 0\n", "encoding": "cp1252", "crlf": True, "bom": False}
    sharefiles.write_text(root, "scripts/build.bat", "echo più\nexit 1\n", "cp1252", True)
    assert (root / "scripts" / "build.bat").read_bytes() == "echo più\r\nexit 1\r\n".encode("cp1252")
    with pytest.raises(FileRefused, match="cannot be written in cp1252"):
        sharefiles.write_text(root, "scripts/build.bat", "日本", "cp1252")
    (root / "bin.dat").write_bytes(b"\x00\x01")
    with pytest.raises(FileRefused, match="not a text file"):
        sharefiles.read_text(root, "bin.dat")
    # through a link: the file it points to, the link stays a link
    sharefiles.write_text(root, "to-outside/far.txt", "near")
    assert (outside / "far.txt").read_text() == "near" and (root / "to-outside").is_symlink()

    assert sharefiles.make_dir(root, "scripts", "out") == "scripts/out"
    for bad in ("a:b", "x?", "con.", "", "..", "a/b"):
        with pytest.raises(FileRefused):
            sharefiles.make_dir(root, "", bad)
    with pytest.raises(FileRefused, match="exists already"):
        sharefiles.make_dir(root, "scripts", "out")
    assert sharefiles.rename(root, "to-outside", "linked") == "linked"
    assert (root / "linked").is_symlink() and outside.is_dir()
    # deleting a link or a folder holding a link never touches what they point to
    (root / "scripts" / "out" / "back").symlink_to(outside)
    sharefiles.delete(root, "scripts")
    sharefiles.delete(root, "linked")
    sharefiles.delete(root, "gone")
    assert (outside / "far.txt").read_text() == "near" and sorted(p.name for p in root.iterdir()) == ["bin.dat"]
    with pytest.raises(FileRefused, match="in its settings"):
        sharefiles.delete(root, "")


async def test_share_files_through_the_routes(client, tmp_path):
    folder = tmp_path / "shares"
    await client.post("/api/vm-shares/save", headers=auth(), json={"folder": str(folder)})
    assert (await client.post("/api/vm-shares/save", headers=auth(), json={"name": "scripts", "letter": "S"})).status_code == 200
    api = "/api/vm-shares/scripts/files"
    assert (await client.post(f"{api}/mkdir", headers=auth(), json={"path": "", "name": "bin"})).json()["path"] == "bin"
    resp = await client.post(f"{api}/upload?path=bin&name=run.bat", headers={**auth(), "Content-Type": "application/octet-stream"},
                             content=b"echo 1\r\n")
    assert resp.json() == {"name": "run.bat", "renamed": False}
    resp = await client.post(f"{api}/upload?path=bin&name=run.bat", headers={**auth(), "Content-Type": "application/octet-stream"},
                             content=b"echo 2\r\n")
    assert resp.json() == {"name": "run-1.bat", "renamed": True}
    details = [e["detail"] for e in client.app.state.access_log.recent()]
    assert any("shared space scripts: bin/run-1.bat uploaded (8 bytes)" in d for d in details), details[-5:]
    assert (await client.post(f"{api}/upload?path=bin&name=a:b", headers=auth(), content=b"x")).status_code == 400
    listed = (await client.get(f"{api}?path=bin", headers=auth())).json()
    assert listed["path"] == "bin" and [e["name"] for e in listed["entries"]] == ["run-1.bat", "run.bat"]
    assert (await client.get(f"{api}?path=..", headers=auth())).status_code == 400
    assert (await client.get(f"{api}?path=nope", headers=auth())).status_code == 404
    text = (await client.get(f"{api}/text?path=bin/run.bat", headers=auth())).json()
    assert text["text"] == "echo 1\n" and text["crlf"]
    resp = await client.post(f"{api}/text", headers=auth(), json={**text, "path": "bin/run.bat", "text": "echo 3\n"})
    assert resp.status_code == 200
    download = await client.get(f"{api}/download?path=bin/run.bat", headers=auth())
    assert download.content == b"echo 3\r\n" and 'filename="run.bat"' in download.headers["content-disposition"]
    assert any("shared space scripts: bin/run.bat" in e["detail"] for e in client.app.state.access_log.recent()
               if e["event"] == "download")
    assert (await client.post(f"{api}/rename", headers=auth(), json={"path": "bin/run-1.bat", "name": "two.bat"})).json()["path"] == "bin/two.bat"
    assert (await client.post(f"{api}/delete", headers=auth(), json={"path": "bin/two.bat"})).status_code == 200
    assert sorted(p.name for p in (folder / "scripts" / "bin").iterdir()) == ["run.bat"]
    assert (await client.post(f"{api}/chmod", headers=auth(), json={"path": "bin"})).status_code == 404
    assert (await client.get("/api/vm-shares/nope/files", headers=auth())).status_code == 404
    page = await client.get("/vms/shares/scripts", headers=auth())
    assert page.status_code == 200 and 'data-api="/api/vm-shares/scripts/files"' in page.text
    assert "\\\\vboxsvr\\omniacli-scripts" in page.text
    assert 'href="/objects/space/scripts"' in (await client.get("/vms", headers=auth())).text
    # a token is given none of it: a space it cannot read is one that is not there
    from .test_vbox import DEV_TOKEN
    dev = {"Authorization": f"Bearer {DEV_TOKEN}"}
    assert (await client.get(f"{api}?path=", headers=dev)).status_code == 404


async def test_a_command_sent_to_a_linked_backup_syncs_the_spaces(linked, tmp_path, monkeypatch):
    """Its synced spaces go there before the command, and what it made
    comes back after it, failed or not."""
    here, there = linked
    for client in (here, there):
        resp = await client.post("/api/vm-shares/save", headers=auth() | {"Origin": str(client.base_url)},
                                 json={"folder": str(tmp_path / f"{client.base_url.host}-spaces")})
        assert resp.status_code == 200, resp.text
    seen_by = {"build": "write"}
    for share in ({"name": "work", "scope": "linked", "links": ["office"], "machines": seen_by},
                  {"name": "other", "scope": "linked", "machines": seen_by},
                  {"name": "tools", "scope": "local", "machines": seen_by}):
        assert (await _post_json(here, "/api/vm-shares/save", share)).status_code == 200
    work_here, work_there = tmp_path / "omniacli.test-spaces" / "work", tmp_path / "there.test-spaces" / "work"
    (work_here / "build.bat").write_text("echo build\n")
    (tmp_path / "omniacli.test-spaces" / "tools" / "local.txt").write_text("stays here\n")
    seen = {}
    original = VBoxLinux.run_command

    async def run_command(self, job, vm, host, script, args, timeout):
        if script in ("/root/build.sh", "/root/broken.sh"):
            seen["script there"] = (work_there / "build.bat").read_text()
            (work_there / "out").mkdir(exist_ok=True)
            (work_there / "out" / "setup.exe").write_text(f"made by {script}\n")
        if script == "/root/broken.sh":
            raise JobFailed("the build broke")
        return await original(self, job, vm, host, script, args, timeout)
    monkeypatch.setattr(VBoxLinux, "run_command", run_command)
    machines = yaml.safe_load(here.settings.virtual_machines_file.read_text())
    machines["build"]["vm"] = "ghost"
    here.settings.virtual_machines_file.write_text(yaml.safe_dump(machines))

    data = await _job(here, (await _post(here, "/api/virtual-machines/build/run/build")).json()["job"])
    assert data["status"] == "success", (data["error"], data["lines"])
    log = "\n".join(data["lines"])
    assert seen["script there"] == "echo build\n"
    assert (work_here / "out" / "setup.exe").read_text() == "made by /root/build.sh\n"
    assert "the shared space work: synced with office before the command" in log
    assert "the shared space work: 1 sent, 0 received, 0 conflicts" in log
    assert "the shared space work: 0 sent, 1 received, 0 conflicts" in log
    assert "the shared space other is not synced with office: build2 on office does not get its files" in log
    assert "tools" not in log and not (tmp_path / "there.test-spaces" / "tools").exists()
    assert log.index("synced with office before") < log.index("compiled") < log.index("synced with office after")

    # a command that fails: its files come back all the same
    there_machines = yaml.safe_load(there.settings.virtual_machines_file.read_text())
    there_machines["build2"]["commands"]["broken"] = {"script": "/root/broken.sh"}
    there.settings.virtual_machines_file.write_text(yaml.safe_dump(there_machines))
    machines["build"]["commands"]["broken"] = {"script": "/root/broken.sh"}
    here.settings.virtual_machines_file.write_text(yaml.safe_dump(machines))
    data = await _job(here, (await _post(here, "/api/virtual-machines/build/run/broken")).json()["job"])
    assert data["status"] == "failed" and "broken on build2 on office failed" in data["error"], data["error"]
    assert (work_here / "out" / "setup.exe").read_text() == "made by /root/broken.sh\n"


async def _post_json(client, path, body):
    return await client.post(path, headers=auth() | {"Origin": str(client.base_url)}, json=body)


async def test_a_machine_started_for_commands_is_shut_down_when_idle(client, fake_vbox, monkeypatch):
    """The command returns at once; the machine it started is shut down when
    no other command came for _VM_IDLE_SHUTDOWN seconds after the last one."""
    import asyncio

    from omniacli import app as app_module

    monkeypatch.setattr(app_module, "_VM_IDLE_SHUTDOWN", 0.4)
    data = fake_vbox()
    data["vms"][0].update(root_password="s3cret", scripts={"/root/build.sh": {"output": "compiled"}})
    fake_vbox(vms=data["vms"])
    original = VBoxLinux.run_command

    async def run_command(self, job, vm, host, script, args, timeout):
        if args == ["slow"]:
            await asyncio.sleep(0.8)  # longer than the idle wait
        return await original(self, job, vm, host, script, args, timeout)
    monkeypatch.setattr(VBoxLinux, "run_command", run_command)
    resp = await client.post("/api/virtual-machines/save", headers=auth(), json={
        "name": "build", "type": "vbox_linux", "values": {"vm": "debian13", "settle": 0},
        "guest_user": "root", "guest_password": "s3cret",
        "commands": {"build": {"script": "/root/build.sh"}, "slow": {"script": "/root/build.sh", "args": "slow"}}})
    assert resp.status_code == 200, resp.text
    state = lambda: fake_vbox()["vms"][0]["state"]  # noqa: E731

    async def run(command):
        return (await client.post(f"/api/virtual-machines/build/run/{command}", headers=auth())).json()["job"]

    # it ends with the machine running, its shutdown due
    data = await wait_job(client, await run("build"))
    assert data["status"] == "success" and state() == "running"
    assert "build stays running: shut down at" in data["lines"][-1]
    [row] = (await client.get("/api/virtual-machines", headers=auth())).json()["machines"]
    assert row["idle_until"]
    # a command, then a queued one, within the wait: no shutdown before both ended
    first, second = await run("slow"), await run("build")
    await wait_job(client, first)
    assert state() == "running"
    data = await wait_job(client, second)
    assert data["status"] == "success" and state() == "running"
    await _shut_when_idle(fake_vbox, client)
    jobs = (await client.get("/api/jobs", headers=auth())).json()["jobs"]
    assert jobs[0]["title"] == "Shut down build: no command for 0.0 minutes" and jobs[0]["source"] == "idle machine"
    assert [j["title"] for j in jobs].count(jobs[0]["title"]) == 1
    # started by a person: left running
    await wait_job(client, (await client.post("/api/virtual-machines/build/start", headers=auth())).json()["job"])
    await wait_job(client, await run("build"))
    await asyncio.sleep(0.8)
    assert state() == "running"
    [row] = (await client.get("/api/virtual-machines", headers=auth())).json()["machines"]
    assert row["idle_until"] == ""


async def test_an_idle_shutdown_waits_for_the_other_machine_of_its_vm(client, fake_vbox, monkeypatch):
    """Two machines on one VM: the one that started it is not shut down while
    the other runs a command on it, and is once both are idle."""
    import asyncio

    from omniacli import app as app_module

    monkeypatch.setattr(app_module, "_VM_IDLE_SHUTDOWN", 0.3)
    data = fake_vbox()
    data["vms"][0].update(root_password="s3cret", scripts={"/root/build.sh": {"output": "compiled"}})
    fake_vbox(vms=data["vms"])
    original = VBoxLinux.run_command

    async def run_command(self, job, vm, host, script, args, timeout):
        if args == ["slow"]:
            await asyncio.sleep(1.0)
        return await original(self, job, vm, host, script, args, timeout)
    monkeypatch.setattr(VBoxLinux, "run_command", run_command)
    for name in ("a", "b"):
        resp = await client.post("/api/virtual-machines/save", headers=auth(), json={
            "name": name, "type": "vbox_linux", "values": {"vm": "debian13", "settle": 0},
            "guest_user": "root", "guest_password": "s3cret",
            "commands": {"build": {"script": "/root/build.sh"}, "slow": {"script": "/root/build.sh", "args": "slow"}}})
        assert resp.status_code == 200, resp.text
    await wait_job(client, (await client.post("/api/virtual-machines/a/run/build", headers=auth())).json()["job"])
    slow = (await client.post("/api/virtual-machines/b/run/slow", headers=auth())).json()["job"]
    await asyncio.sleep(0.6)  # a's wait is over while b runs
    assert fake_vbox()["vms"][0]["state"] == "running"
    await wait_job(client, slow)
    await _shut_when_idle(fake_vbox, client)


async def test_a_windows_machine_is_shut_down_from_inside(client, fake_vbox):
    """vbox_windows: shutdown /s /t 0 as its account (its lock screen ignores
    the power button); the power button when it cannot be asked."""
    data = fake_vbox()
    data["vms"][0].update(guest_user="uomnia", root_password="s3cret", ignores_acpi=True,
                          scripts={r"C:\Windows\System32\cmd.exe": {"output": "built"}})
    fake_vbox(vms=data["vms"])
    resp = await client.post("/api/virtual-machines/save", headers=auth(), json={
        "name": "win", "type": "vbox_windows", "values": {"vm": "debian13", "settle": 0, "shutdown_timeout": 10},
        "guest_user": "uomnia", "guest_password": "s3cret",
        "commands": {"build": {"script": r"C:\Windows\System32\cmd.exe", "args": "/c build.bat"}}})
    assert resp.status_code == 200, resp.text
    saved = yaml.safe_load(client.settings.virtual_machines_file.read_text())["win"]
    assert saved["type"] == "vbox_windows" and "shutdown" not in saved  # guest: the default
    data = await wait_job(client, (await client.post("/api/virtual-machines/win/start", headers=auth())).json()["job"])
    assert data["status"] == "success" and fake_vbox()["vms"][0]["state"] == "running"
    data = await wait_job(client, (await client.post("/api/virtual-machines/win/shutdown", headers=auth())).json()["job"])
    assert data["status"] == "success", data
    assert any("Asking Windows to shut down: C:\\Windows\\System32\\shutdown.exe /s /t 0 as uomnia" in line
               for line in data["lines"])
    assert fake_vbox()["vms"][0]["state"] == "poweroff"
    assert fake_vbox()["vms"][0]["ran"][-1] == [r"C:\Windows\System32\shutdown.exe", "/s", "/t", "0"]
    # a restart too
    await wait_job(client, (await client.post("/api/virtual-machines/win/start", headers=auth())).json()["job"])
    data = await wait_job(client, (await client.post("/api/virtual-machines/win/restart", headers=auth())).json()["job"])
    assert data["status"] == "success" and fake_vbox()["vms"][0]["state"] == "running"
    assert sum(r[0].endswith("shutdown.exe") for r in fake_vbox()["vms"][0]["ran"]) == 2

    # no account that works: the power button (ignored here: it fails saying so)
    vm = fake_vbox()["vms"][0]
    vm["root_password"] = "changed"
    fake_vbox(vms=[vm, *fake_vbox()["vms"][1:]])
    data = await wait_job(client, (await client.post("/api/virtual-machines/win/shutdown", headers=auth())).json()["job"])
    assert data["status"] == "failed" and "pressing its power button" in "\n".join(data["lines"])
    assert "its system did not shut down" in data["error"]

    # the power button when so set; the page offers the type
    page = (await client.get("/vms", headers=auth())).text
    assert "VirtualBox VM (Windows)" in page and "(Windows)" in page
    assert "shutdown is guest or acpi or poweroff" in virtualmachines.parse_machine(
        "w", {"type": "vbox_windows", "vm": "x", "shutdown": "nope"}, TYPES).error
    assert "shutdown is acpi or poweroff" in virtualmachines.parse_machine(
        "l", {"type": "vbox_linux", "vm": "x", "shutdown": "guest"}, TYPES).error


async def test_a_build_takes_a_machine_of_a_linked_omniacli(linked, tmp_path, monkeypatch):
    """build_on names a machine there: the build holds it (no other job
    there may use it, the hold is let go at the end), each step of its
    script goes there with the spaces of sync sent before and brought back
    after, its log followed here."""
    import asyncio
    from .test_build_jobs import build_script, env_of, wait_for
    here, there = linked
    for client in (here, there):
        assert (await _post_json(client, "/api/vm-shares/save",
                                 {"folder": str(tmp_path / f"{client.base_url.host}-spaces")})).status_code == 200
    assert (await _post_json(here, "/api/vm-shares/save",
                             {"name": "work", "scope": "linked", "links": ["office"]})).status_code == 200
    work_here, work_there = tmp_path / "omniacli.test-spaces" / "work", tmp_path / "there.test-spaces" / "work"
    (work_here / "api").mkdir()
    (work_here / "api" / "step.bat").write_text("echo build\n")
    (work_here / "elsewhere.txt").write_text("not this build's\n")
    seen = {}
    original = VBoxLinux.run_command

    async def run_command(self, job, vm, host, script, args, timeout):
        if script == "/root/step.sh":
            seen["there"] = (work_there / "api" / "step.bat").read_text()
            (work_there / "api" / "setup.exe").write_text("made there\n")
            job.log("compiled there")
            return
        return await original(self, job, vm, host, script, args, timeout)
    monkeypatch.setattr(VBoxLinux, "run_command", run_command)

    script = build_script(tmp_path)
    here.settings.builds_file.write_text(yaml.safe_dump({"api": {
        "build_on": ["office:build2"], "sync": ["work/api"], "script": {"program": str(script), "args": ["one"]}}}))
    row = (await here.get("/api/builds", headers=auth())).json()["builds"][0]
    assert row["problems"] == [] and row["sync"] == ["work/api"]
    job = (await _post(here, "/api/builds/api/run")).json()["job"]
    await wait_for(tmp_path / "one.env", "the build script")
    env = env_of(tmp_path, "one")
    assert env["OMNIACLI_MACHINE"] == "office:build2"
    token = {"Authorization": f"Bearer {env['OMNIACLI_TOKEN']}"}

    # held there: a job of another there is refused, a hold of another link too
    resp = await _post_json(there, "/api/virtual-machines/build2/run/build", {})
    assert resp.status_code == 400 and "taken by the build job link office/" in resp.json()["error"], resp.text
    rows = {m["name"]: m for m in (await there.get("/api/virtual-machines", headers=auth())).json()["machines"]}
    assert rows["build2"]["busy"]

    # a step: there, with the spaces around it
    resp = await here.post("/api/virtual-machines/office%3Abuild2/script", headers=token,
                           json={"script": "/root/step.sh", "label": "api compile"})
    assert resp.status_code == 200, resp.text
    step = await _job(here, resp.json()["job"])
    assert step["status"] == "success", (step["error"], step["lines"])
    log = "\n".join(step["lines"])
    assert seen["there"] == "echo build\n" and (work_here / "api" / "setup.exe").read_text() == "made there\n"
    assert not (work_there / "elsewhere.txt").exists()
    assert "the shared space work/api: synced with office before the step" in log and "compiled there" in log
    assert log.index("before the step") < log.index("compiled there") < log.index("after the step")
    assert step["title"] == "api compile on office:build2" and step["machines"] == ["office:build2"]
    # another machine's name, or a step of no build: refused
    resp = await here.post("/api/virtual-machines/office%3Aother/script", headers=token, json={"script": "/x"})
    assert resp.status_code == 400 and "takes only the steps of the build that took it" in resp.json()["error"]

    (tmp_path / "one.go").write_text("0")
    data = await _job(here, job)
    assert data["status"] == "success", (data["error"], data["lines"])
    assert data["result"]["machine"] == "office:build2" and data["machines"] == ["office:build2"]
    # let go there: its jobs run again
    resp = await _post(there, "/api/virtual-machines/build2/run/build")
    assert (await _job(there, resp.json()["job"]))["status"] == "success"


async def test_a_linked_build_machine_busy_or_unreachable(linked, tmp_path, monkeypatch):
    """The machine there busy: the build waits; held too long without a
    step: the hold ends there by itself; refused by the hold route to all
    but a link."""
    import asyncio
    from omniacli import app as app_module
    from .test_build_jobs import build_script, wait_for
    here, there = linked
    monkeypatch.setattr(app_module, "_BUILD_WAIT", 0.1)
    # busy there: a slow command
    slow = (await _post(there, "/api/virtual-machines/build2/run/slow")).json()["job"]
    await _job(there, slow, until=("running",))
    script = build_script(tmp_path)
    here.settings.builds_file.write_text(yaml.safe_dump({"api": {
        "build_on": ["office:build2"], "script": {"program": str(script), "args": ["one"]}}}))
    row = (await here.get("/api/builds", headers=auth())).json()["builds"][0]
    assert row["problems"] == ["build_on names machines of office, but sync names no shared space: "
                               "its files do not reach them"]
    job = (await _post(here, "/api/builds/api/run")).json()["job"]
    for _ in range(100):
        lines = (await here.get(f"/api/jobs/{job}", headers=auth())).json()["lines"]
        if any("waiting for a free build machine" in line for line in lines):
            break
        await asyncio.sleep(0.05)
    assert any("build2 on office: build2 is busy" in line for line in lines), lines
    assert (await _post(there, f"/jobs/{slow}/stop"))
    await wait_for(tmp_path / "one.env", "the build script")
    # a user of there cannot hold: only a link
    resp = await _post_json(there, "/api/virtual-machines/build2/hold", {"hold": "x"})
    assert resp.status_code == 400 and "Only a linked OmniaCLI" in resp.json()["error"]
    # no step for the lease: let go there by itself
    monkeypatch.setattr(app_module, "_HOLD_LEASE", 0)
    rows = {m["name"]: m for m in (await there.get("/api/virtual-machines", headers=auth())).json()["machines"]}
    assert not rows["build2"]["busy"]
    (tmp_path / "one.go").write_text("0")
    data = await _job(here, job)
    assert data["status"] == "success"
    assert not any("not let go" in line for line in data["lines"]), data["lines"]
