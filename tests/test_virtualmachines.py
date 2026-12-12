# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Virtual machines (virtualmachines.py): their file, the types as plugins
(plugin_api.VmType), the VirtualBox type (vboxtype.py) against the fake
VBoxManage (fake_vboxmanage.py), and the routes of the Virtual machines page."""

import pytest
import yaml

from omniacli import plugins, vbox, virtualmachines
from omniacli.config import ConfigError
from omniacli.jobs import Job, JobFailed
from omniacli.plugin_api import VM_TYPE_API, VmState, VmType
from omniacli.vboxtype import VBoxLinux

from .test_vbox import auth, client, fake_vbox, wait_job  # noqa: F401 (fixtures)

TYPES = {"vbox_linux": VBoxLinux()}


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
    assert vms["build"].options == {"vm": "OdooPLM 2.12 Compile", "shutdown": "acpi", "shutdown_timeout": 300}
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
        "name": "build", "type": "vbox_linux", "label": "The build VM", "values": {"vm": "debian13"}})
    assert resp.status_code == 200, resp.text
    resp = await client.post(save, headers=auth(), json={
        "name": "build-2", "type": "vbox_linux", "values": {"vm": "old"}, "backup_vm": "build"})
    assert resp.status_code == 200, resp.text
    for body, message in [
        ({"name": "build", "type": "vbox_linux", "values": {"vm": "x"}}, "already exists"),
        ({"name": "x", "type": "nope", "values": {}}, "No type nope"),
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
    assert listed["build-2"]["state"] == "running" and listed["build-2"]["backup"] == {"vm": "build"}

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
    assert page.status_code == 200
    assert 'data-machine="build"' in page.text and "The build VM" in page.text
    # both VirtualBox VMs are machines already: no "Add as machine" on their rows
    assert "<button type=\"button\" data-add-machine>" not in page.text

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
    assert 'data-machine="build"' in page.text and "not on the PATH" in page.text
    assert "template-dialog" not in page.text and "New VM from a template" not in page.text
    resp = await client.post("/api/virtual-machines/build/start", headers=auth())
    assert resp.status_code == 400 and "not on the PATH" in resp.json()["error"]
    plugins_page = await client.get("/plugins", headers=auth())
    assert "Types of virtual machine" in plugins_page.text and "vbox_linux" in plugins_page.text
