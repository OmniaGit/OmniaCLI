# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""VirtualBox machines (vbox.py): the parsing of VBoxManage's answers, the
Virtual machines page, and a VM made from a template against a fake
VBoxManage (fake_vboxmanage.py)."""

import asyncio
import base64
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import yaml

from omniacli import cli, containertype, sshlinks, vbox
from omniacli.app import create_app
from omniacli.auth import hash_token
from omniacli.config import load_access, load_links, parse_settings

from .conftest import BasicAsSession, PASSWORD, USER_HASH

HOST = "omniacli.test"
TEMPLATE_PASSWORD = "template-root"
ADMIN_TOKEN = "vm-admin-token"
DEV_TOKEN = "vm-dev-token"
RELEASE_TOKEN = "vm-release-link-token"


def auth(user="admin"):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{PASSWORD}".encode()).decode(),
            "Origin": f"http://{HOST}"}


def ed25519_key(tmp_path) -> str:
    key = tmp_path / "guest_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    return " ".join(key.with_suffix(".pub").read_text().split()[:2])


@pytest.fixture
def fake_vbox(tmp_path, monkeypatch):
    """A machine with a template-ready VM (VDI, host-only), an old one with a
    VMDK, and the fake VBoxManage on it."""
    folder = "/vms/Linux/debian13"
    state = {"calls": [], "disks": {
        f"{folder}/debian13.vdi": {"format": "VDI", "capacity": 20480},
        "/vms/old/old.vmdk": {"format": "VMDK", "capacity": 10240},
    }, "vms": [
        {"name": "debian13", "uuid": "26b4f8bc-ec48-403b-aa2a-40159342cdae", "ostype": "Debian (64-bit)",
         "folder": folder, "disk": f"{folder}/debian13.vdi", "cpus": 2, "memory": 2048, "state": "poweroff",
         "nics": {"1": ["nat", "080027CF4874"], "2": ["hostonly", "0800278F8F4B"]}, "extradata": {},
         "root_password": TEMPLATE_PASSWORD, "host_key": ed25519_key(tmp_path)},
        {"name": "old", "uuid": "e7b4da72-b02f-490d-86c8-d1186f991a04", "ostype": "Windows 11 (64-bit)",
         "folder": "/vms/old", "disk": "/vms/old/old.vmdk", "cpus": 4, "memory": 8192, "state": "running",
         "nics": {"1": ["nat", "080027000001"]}, "extradata": {}, "root_password": "x", "host_key": ""},
    ]}
    state_file = tmp_path / "vbox_state.json"
    state_file.write_text(json.dumps(state))
    script = tmp_path / "VBoxManage"
    # its state in the script: OmniaCLI runs programs with the environment it had when imported (ops._ENV)
    script.write_text(f"#!/bin/sh\nFAKE_VBOX_STATE={state_file} exec {sys.executable} "
                      f"{Path(__file__).with_name('fake_vboxmanage.py')} \"$@\"\n")
    script.chmod(0o755)
    monkeypatch.setattr(vbox, "VBOXMANAGE", str(script))
    monkeypatch.setattr(vbox, "POLL", 0.01)
    monkeypatch.setattr(vbox, "TUNNEL_WAIT", 0.05)
    # the new link's tunnel: an ssh that ends at once (the tunnel is not tested here)
    monkeypatch.setattr(sshlinks, "SSH_COMMAND", "/bin/false")
    monkeypatch.setattr(sshlinks, "RETRY_SECONDS", (30.0,))

    def read(**changes):
        """The fake's state; changes: keys of it set first."""
        data = json.loads(state_file.read_text())
        if changes:
            data.update(changes)
            state_file.write_text(json.dumps(data))
        return data
    return read


@pytest.fixture
async def client(tmp_path):
    conf = tmp_path / "conf"
    conf.mkdir()
    settings = parse_settings({
        "auth": {"users": {"admin": USER_HASH, "dev": {"password": USER_HASH, "role": "developer"}},
                 # MCP tokens (test_virtualmachines: the machine tools)
                 "tokens": {"vm-admin": {"token": hash_token(ADMIN_TOKEN), "role": "admin"},
                            "vm-dev": {"token": hash_token(DEV_TOKEN), "role": "developer"}},
                 # links (test_virtualmachines: omniacli machine, as a build script uses it)
                 "links": {"release": {"token": hash_token(RELEASE_TOKEN), "role": "admin"},
                           "watcher": {"token": hash_token(DEV_TOKEN + "-link"), "role": "developer"}}},
        "backup_dir": str(tmp_path / "backups"), "jobs_dir": str(tmp_path / "jobs"),
        "servers_file": "servers.yaml",
    }, base_dir=conf)
    app = create_app(settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(app)), base_url=f"http://{HOST}") as c:
        c.settings = settings
        c.app = app
        yield c


async def wait_job(client, job_id):
    for _ in range(400):
        data = (await client.get(f"/api/jobs/{job_id}", headers=auth())).json()
        if data["status"] in ("success", "failed", "interrupted", "stopped"):
            return data
        await asyncio.sleep(0.05)
    raise AssertionError("job did not finish")


# --- VBoxManage's answers ----------------------------------------------------


def test_machine_from_info_takes_the_hard_disk_and_the_adapters():
    info = vbox.parse_machine_readable("\n".join([
        'name="vm one"', 'UUID="26b4f8bc-ec48-403b-aa2a-40159342cdae"', 'VMState="running"', 'cpus=2', 'memory=4096',
        'CfgFile="/vms/vm one/vm one.vbox"', '"IDE-1-0"="emptydrive"', '"SATA-IsEjected-1-0"="off"',
        '"SATA-0-0"="/vms/vm one/disk.vdi"', '"SATA-ImageUUID-0-0"="5be00c4c"', '"SATA-1-0"="/isos/x.iso"',
        'nic1="nat"', 'macaddress1="080027CF4874"', 'nic2="hostonly"', 'macaddress2="0800278F8F4B"', 'nic3="none"']))
    m = vbox.machine_from_info(info, '{"label": "base"}', None)
    assert (m.name, m.state, m.cpus, m.memory_mb) == ("vm one", "running", 2, 4096)
    assert m.disk == "/vms/vm one/disk.vdi"
    assert m.folder == "/vms/vm one"
    assert m.host_only_mac() == "0800278F8F4B"
    assert m.template == {"label": "base"} and m.managed is None


def test_list_and_properties():
    assert vbox.parse_list('"W11-IV25-SW25" {f11dde6e-aa42-4136-9bb9-2deb29efb86e}\n"OdooPLM 2.12 Compile" '
                           '{e8b471b0-262a-47e5-b142-e73399aff64c}') == [
        ("W11-IV25-SW25", "f11dde6e-aa42-4136-9bb9-2deb29efb86e"),
        ("OdooPLM 2.12 Compile", "e8b471b0-262a-47e5-b142-e73399aff64c")]
    # as VirtualBox 7.0.26 prints them
    props = vbox.parse_properties(
        "/VirtualBox/GuestInfo/Net/0/V4/IP        = '192.168.56.108'               @ 2026-11-30T16:40:55.005Z\n"
        "/VirtualBox/GuestInfo/Net/Count                  = '1'                            @ 2026-12-02T07:54:48.115Z")
    assert props["/VirtualBox/GuestInfo/Net/0/V4/IP"] == ("192.168.56.108", "2026-11-30T16:40:55.005Z")


def test_host_names_and_new_machine_checks():
    assert vbox.host_name_of("Odoo_Customer.1") == "odoo-customer-1"
    spec = vbox.NewMachine("debian13", "new", 40, 2, 4096)
    vbox.check_new(spec, {"debian13"}, set())
    for bad, message in [(vbox.NewMachine("debian13", "debian13", 40, 2, 4096), "already exists"),
                         (vbox.NewMachine("debian13", "a b", 40, 2, 4096), "letters"),
                         (vbox.NewMachine("debian13", "new", 0, 2, 4096), "Disk"),
                         (vbox.NewMachine("debian13", "new", 40, 0, 4096), "CPUs")]:
        with pytest.raises(ValueError, match=message):
            vbox.check_new(bad, {"debian13"}, set())
    with pytest.raises(ValueError, match="link named new"):
        vbox.check_new(spec, set(), {"new"})


def test_passwords_file_is_private(tmp_path):
    path = tmp_path / "vm_passwords.yaml"
    vbox.save_passwords(path, {"u1": {"name": "a", "user": "root", "password": "p"}})
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert vbox.load_passwords(path) == {"u1": {"name": "a", "user": "root", "password": "p"}}
    assert vbox.load_passwords(tmp_path / "none.yaml") == {}
    assert len(vbox.new_password()) == vbox.PASSWORD_LENGTH


def test_the_first_run_script_is_valid_shell():
    subprocess.run(["sh", "-n", str(Path(vbox.__file__).with_name("vm_first_run.sh"))], check=True)


# --- the page ---------------------------------------------------------------


async def test_no_virtualbox_no_page(client, monkeypatch):
    # no type of machine usable here: neither VirtualBox nor Docker
    monkeypatch.setattr(vbox, "VBOXMANAGE", "/nowhere/VBoxManage")
    monkeypatch.setattr(containertype.ContainerLinux, "available", lambda self: "no docker")
    assert (await client.get("/vms", headers=auth())).status_code == 404
    assert "/vms" not in (await client.get("/", headers=auth())).text


async def test_page_lists_the_vms_for_admins_only(client, fake_vbox):
    page = await client.get("/vms", headers=auth())
    assert page.status_code == 200
    assert "debian13" in page.text and "old" in page.text and "Make template" in page.text
    # reached from the list of the Virtual machine objects, no longer from the menu
    assert 'href="/vms"' in (await client.get("/objects/machine", headers=auth())).text
    assert (await client.get("/vms", headers=auth("dev"))).status_code == 403


async def test_a_template_needs_a_vdi_a_host_only_adapter_and_root_password(client, fake_vbox):
    old = await client.post("/api/vms/old/template/set", json={"password": "x"}, headers=auth())
    assert old.status_code == 400 and "running" in old.json()["error"]
    missing = await client.post("/api/vms/debian13/template/set", json={"label": "base"}, headers=auth())
    assert missing.status_code == 400 and "password" in missing.json()["error"]
    ok = await client.post("/api/vms/debian13/template/set", json={"label": "Debian 13", "password": TEMPLATE_PASSWORD},
                           headers=auth())
    assert ok.json() == {"ok": True}
    mark = json.loads(next(v for v in fake_vbox()["vms"] if v["name"] == "debian13")["extradata"][vbox.TEMPLATE_KEY])
    assert mark["label"] == "Debian 13" and mark["by"] == "admin"
    shown = await client.post("/api/vms/debian13/password", headers=auth())
    assert shown.json()["password"] == TEMPLATE_PASSWORD
    assert (await client.post("/api/vms/debian13/password", headers=auth("dev"))).status_code == 403
    # a VMDK cannot grow: no template
    problems = await vbox.template_problems(await vbox.machine("old"))
    assert any("VMDK" in p for p in problems) and any("host-only" in p for p in problems)
    gone = await client.post("/api/vms/debian13/template/unset", headers=auth())
    assert gone.json() == {"ok": True}
    assert vbox.TEMPLATE_KEY not in next(v for v in fake_vbox()["vms"] if v["name"] == "debian13")["extradata"]
    assert (await client.post("/api/vms/debian13/password", headers=auth())).status_code == 404


async def test_start_and_stop(client, fake_vbox):
    assert (await client.post("/api/vms/debian13/shutdown", headers=auth())).status_code == 400
    assert (await client.post("/api/vms/debian13/start", headers=auth())).json() == {"ok": True}
    assert (await client.post("/api/vms/debian13/start", headers=auth())).status_code == 400
    assert (await client.post("/api/vms/debian13/poweroff", headers=auth())).json() == {"ok": True}
    calls = fake_vbox()["calls"]
    assert ["startvm", "26b4f8bc-ec48-403b-aa2a-40159342cdae", "--type", "headless"] in calls
    assert ["controlvm", "26b4f8bc-ec48-403b-aa2a-40159342cdae", "poweroff"] in calls


# --- a VM from a template -----------------------------------------------------


async def make_template(client):
    resp = await client.post("/api/vms/debian13/template/set", json={"label": "base", "password": TEMPLATE_PASSWORD},
                             headers=auth())
    assert resp.json() == {"ok": True}


async def test_a_vm_from_a_template(client, fake_vbox):
    await make_template(client)
    resp = await client.post("/api/vms/create", json={"template": "debian13", "name": "Odoo_one", "disk_gb": 40,
                                                       "cpus": 4, "memory_mb": 8192}, headers=auth())
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "success", job["lines"]
    state = fake_vbox()
    vm = next(v for v in state["vms"] if v["name"] == "Odoo_one")
    template = next(v for v in state["vms"] if v["name"] == "debian13")
    # next to its template, the template's mark off, its own on
    assert vm["folder"] == "/vms/Linux/Odoo_one"
    assert vbox.TEMPLATE_KEY not in vm["extradata"]
    assert json.loads(vm["extradata"][vbox.VM_KEY]) == {"template": "debian13", "link": "Odoo_one"}
    assert vbox.TEMPLATE_KEY in template["extradata"]
    assert state["disks"][vm["disk"]]["capacity"] == 40 * 1024
    assert (vm["cpus"], vm["memory"]) == (4, 8192)
    # inside it: its host name, the link's SSH user, a new root password kept here
    assert vm["first_run"]["VM_HOSTNAME"] == "odoo-one"
    assert vm["first_run"]["LINK_SSH_USER"] == "omniacli-link"
    assert vm["root_password"] != TEMPLATE_PASSWORD
    passwords = vbox.load_passwords(client.settings.vm_passwords_file)
    assert passwords[vm["uuid"]]["password"] == vm["root_password"]
    assert passwords[template["uuid"]]["password"] == TEMPLATE_PASSWORD
    public = sshlinks.public_key(Path(client.settings.links_file).parent / "ssh")
    assert vm["authorized_keys"].startswith('restrict,port-forwarding,permitopen="127.0.0.1:8090"')
    assert public in vm["authorized_keys"]
    assert "Match User omniacli-link" in vm["sshd_block"]
    # the link: through SSH to the host-only address, the key read inside the VM
    link = load_links(client.settings.links_file)["Odoo_one"]
    assert link.url == "http://127.0.0.1:8090"
    assert (link.ssh.host, link.ssh.user) == ("192.168.56.120", "omniacli-link")
    assert link.ssh.host_key == vm["host_key"]
    assert vm["first_run"]["LINK_HASH"] == hash_token(link.token)
    # no password on any command line
    assert not any(vm["root_password"] in " ".join(call) or TEMPLATE_PASSWORD in " ".join(call)
                   for call in state["calls"])
    page = (await client.get("/vms", headers=auth())).text
    assert "made from debian13" in page and 'href="/links/Odoo_one/"' in page


async def test_a_failed_first_run_keeps_the_template_password(client, fake_vbox):
    await make_template(client)
    fake_vbox(fail_first_run=True)
    resp = await client.post("/api/vms/create", json={"template": "debian13", "name": "two", "disk_gb": 30,
                                                       "cpus": 2, "memory_mb": 2048}, headers=auth())
    job = await wait_job(client, resp.json()["job"])
    assert job["status"] == "failed"
    assert any("not the last partition" in line for line in job["lines"])
    vm = next(v for v in fake_vbox()["vms"] if v["name"] == "two")
    # the guest still has the template's: so does OmniaCLI
    assert vbox.load_passwords(client.settings.vm_passwords_file)[vm["uuid"]]["password"] == TEMPLATE_PASSWORD
    assert "two" not in load_links(client.settings.links_file)


async def test_create_refuses_before_any_job(client, fake_vbox):
    not_template = await client.post("/api/vms/create", json={"template": "debian13", "name": "n", "disk_gb": 30,
                                                               "cpus": 2, "memory_mb": 2048}, headers=auth())
    assert not_template.status_code == 400 and "not a template" in not_template.json()["error"]
    await make_template(client)
    taken = await client.post("/api/vms/create", json={"template": "debian13", "name": "old", "disk_gb": 30,
                                                        "cpus": 2, "memory_mb": 2048}, headers=auth())
    assert taken.status_code == 400 and "already exists" in taken.json()["error"]
    assert (await client.post("/api/vms/create", json={"template": "debian13", "name": "n", "disk_gb": 30, "cpus": 2,
                                                       "memory_mb": 2048}, headers=auth("dev"))).status_code == 403


# --- the link token written by the CLI (in the VM) ---------------------------


def test_new_link_token_saves_a_hash_given(tmp_path, capsys):
    config = tmp_path / "omniacli.yaml"
    config.write_text(yaml.safe_dump({"auth": {"users": {"admin": USER_HASH},
                                               "links": {"fixed": {"token": hash_token("a"), "role": "user"}}},
                                      "backup_dir": str(tmp_path / "b"), "jobs_dir": str(tmp_path / "j"),
                                      "servers_file": "servers.yaml"}))
    given = hash_token("made-elsewhere")
    assert cli.main(["new-link-token", "host-1", "--role", "admin", "--save", "--hash", given, "-c", str(config)]) == 0
    access = load_access(tmp_path / "users.yaml")
    assert (access.links["host-1"].token, access.links["host-1"].role) == (given, "admin")
    assert oct((tmp_path / "users.yaml").stat().st_mode & 0o777) == "0o600"
    # again: replaced, not doubled; a new token is printed once
    assert cli.main(["new-link-token", "host-1", "--save", "-c", str(config)]) == 0
    printed = capsys.readouterr().out.strip().splitlines()[-1].strip()
    assert load_access(tmp_path / "users.yaml").links["host-1"].token == hash_token(printed)
    # the main configuration's is not touched
    assert cli.main(["new-link-token", "fixed", "--save", "-c", str(config)]) == 1
    assert cli.main(["new-link-token", "bad", "--save", "--hash", "nope", "-c", str(config)]) == 1
