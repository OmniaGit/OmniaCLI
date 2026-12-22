"""A build run as a job (app.run_build): a free build machine taken and
held, the build script run on this host with its own token, its steps on
that machine only, the machine let go at the end."""

import asyncio
import datetime
import hashlib
import json

import yaml

from .conftest import sh
from .test_vbox import auth, client, fake_vbox, wait_job  # noqa: F401 (fixtures)
from .test_virtualmachines import short_idle  # noqa: F401 (fixture)

SAVE = "/api/virtual-machines/save"


def build_script(tmp_path, name="build.sh"):
    """A build script that writes what it was given, then waits for the
    test's go (a file), and exits with the code written in it."""
    script = tmp_path / name
    script.write_text(f"""#!/bin/sh
env | grep '^OMNIACLI_' | sort > "{tmp_path}/$1.env"
pwd > "{tmp_path}/$1.cwd"
mkdir -p "{tmp_path}/out"
[ "$2" = "--no-installer" ] || echo built > "{tmp_path}/out/$1.exe"
for i in $(seq 1 600); do
  [ -f "{tmp_path}/$1.go" ] && exit "$(cat "{tmp_path}/$1.go")"
  sleep 0.05
done
exit 99
""")
    script.chmod(0o755)
    return script


async def wait_for(path, what):
    for _ in range(400):
        if path.exists() and path.read_text():
            return path.read_text()
        await asyncio.sleep(0.05)
    raise AssertionError(f"{what} did not come")


def env_of(tmp_path, run):
    return dict(line.split("=", 1) for line in (tmp_path / f"{run}.env").read_text().splitlines())


async def machines(client, fake_vbox):
    data = fake_vbox()
    data["vms"][0].update(guest_user="builder", root_password="s3cret",
                          scripts={"/home/builder/step.sh": {"output": "step done"}})
    data["vms"][1].update(booted=True, scripts={
        "/mnt/out/one.exe": {"output": "one installed"}, "/mnt/out/two.exe": {"output": "two broke", "exit": 2},
        "/opt/before.sh": {"output": "closing what runs"}, "/opt/after.sh": {"output": "smoke test passed"}})
    fake_vbox(vms=data["vms"])
    for body in ({"name": "builder", "type": "vbox_linux", "role": "build", "values": {"vm": "debian13"},
                  "guest_user": "builder", "guest_password": "s3cret"},
                 {"name": "tester", "type": "vbox_linux", "role": "test", "values": {"vm": "old"},
                  "guest_user": "root", "guest_password": "x"}):
        resp = await client.post(SAVE, headers=auth(), json=body)
        assert resp.status_code == 200, resp.text


async def test_a_build_takes_its_machine_and_lets_it_go(client, fake_vbox, tmp_path, short_idle):
    await machines(client, fake_vbox)
    script = build_script(tmp_path)
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\necho \"$1\" >> {tmp_path}/hooks\n")
    hook.chmod(0o755)
    client.settings.builds_file.write_text(yaml.safe_dump({
        "api": {"label": "api", "build_on": ["builder"], "install_on": ["tester"],
                "script": {"program": str(script), "args": ["one"]},
                "output": str(tmp_path / "out"), "install": {"in_machine": "/mnt/out", "installers": "*.exe"},
                "actions": {"before_build": f"{hook} before", "after_build": f"{hook} after",
                            "before_install": "/opt/before.sh", "after_install": "/opt/after.sh"}},
        "other": {"build_on": ["builder"], "script": {"program": str(script), "args": ["two"]}},
    }))
    listed = (await client.get("/api/builds", headers=auth())).json()["builds"]
    assert [b["name"] for b in listed] == ["api", "other"] and listed[0]["problems"] == []

    job = (await client.post("/api/builds/api/run", headers=auth())).json()["job"]
    # the installer: the script writes it after its env and cwd files
    await wait_for(tmp_path / "out" / "one.exe", "the build script")
    env = env_of(tmp_path, "one")
    assert env["OMNIACLI_MACHINE"] == "builder" and env["OMNIACLI_BUILD"] == job
    assert env["OMNIACLI_URL"].startswith("http://") and "OMNIACLI_TOKEN_FILE" not in env
    assert (tmp_path / "one.cwd").read_text().strip() == str(tmp_path)
    token = {"Authorization": f"Bearer {env['OMNIACLI_TOKEN']}"}

    # its token: a step on its machine, nothing else
    resp = await client.post("/api/virtual-machines/builder/script", headers=token,
                             json={"script": "/home/builder/step.sh", "timeout": 60})
    assert resp.status_code == 200, resp.text
    step = await wait_job(client, resp.json()["job"])
    assert step["status"] == "success" and "step done" in "\n".join(step["lines"]), step
    resp = await client.post("/api/virtual-machines/tester/script", headers=token, json={"script": "/x"})
    assert resp.status_code == 400 and "did not take tester" in resp.json()["error"]
    assert (await client.get("/api/virtual-machines", headers=token)).status_code == 200
    assert (await client.post(SAVE, headers=token, json={"name": "x"})).status_code == 403
    assert (await client.get("/api/builds", headers=token)).status_code == 403
    # nobody else uses the machine while the build holds it
    resp = await client.post("/api/virtual-machines/builder/shutdown", headers=auth())
    assert resp.status_code == 400 and f"taken by the build job {job}" in resp.json()["error"]

    # another build of the same machine waits for it
    second = (await client.post("/api/builds/other/run", headers=auth())).json()["job"]
    for _ in range(100):
        lines = (await client.get(f"/api/jobs/{second}", headers=auth())).json()["lines"]
        if any("waiting for a free build machine" in line for line in lines):
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError(lines)
    assert f"taken by the build job {job}" in "\n".join(lines)

    (tmp_path / "one.go").write_text("0")
    data = await wait_job(client, job)
    assert data["status"] == "success", data
    log = "\n".join(data["lines"])
    assert "--- builder builds it" in log
    assert "--- installing one.exe on tester" in log and "--- tester: OK" in log
    assert data["result"]["installs"] == {"tester": "ok"} and data["result"]["installers"] == ["one.exe"]
    assert fake_vbox()["vms"][1]["ran"] == [["/opt/before.sh"], ["/mnt/out/one.exe"], ["/opt/after.sh"]]
    install_job = next(j for j in (await client.get("/api/jobs", headers=auth())).json()["jobs"]
                       if j["title"] == "Install api on tester")
    install_log = "\n".join((await client.get(f"/api/jobs/{install_job['id']}", headers=auth())).json()["lines"])
    assert "closing what runs" in install_log and "one installed" in install_log and "smoke test passed" in install_log
    assert (tmp_path / "hooks").read_text().split() == ["before", "after"]
    assert data["result"]["machine"] == "builder"
    # the jobs, by machine and by kind
    listed = {j["id"]: j for j in (await client.get("/api/jobs", headers=auth())).json()["jobs"]}
    assert listed[job]["kind"] == "build" and listed[job]["machines"] == ["builder", "tester"]
    assert listed[job]["servers"] == []
    assert listed[install_job["id"]]["kind"] == "install" and listed[install_job["id"]]["machines"] == ["tester"]
    page = (await client.get("/jobs?machine=tester", headers=auth())).text
    assert f'data-job="{job}"' in page and f'data-job="{install_job["id"]}"' in page
    assert f'data-job="{step["id"]}"' not in page
    page = (await client.get("/jobs?machine=builder&kind=machine", headers=auth())).text
    assert f'data-job="{step["id"]}"' in page and f'data-job="{job}"' not in page
    assert '<a href="/jobs?machine=builder" title="Jobs of the virtual machine builder">builder</a>' in page
    machine_page = (await client.get("/objects/machine/builder", headers=auth())).text
    assert 'href="/jobs?machine=builder"' in machine_page
    saved = json.loads((client.settings.jobs_dir / f"{job}.json").read_text())
    assert saved["kind"] == "build" and saved["machines"] == ["builder", "tester"]
    # its token is no more
    assert (await client.get("/api/virtual-machines", headers=token)).status_code == 401

    # the second takes the machine now
    await wait_for(tmp_path / "two.env", "the second build")
    (tmp_path / "two.go").write_text("3")
    data = await wait_job(client, second)
    assert data["status"] == "failed" and "exited with code 3" in data["error"], data


async def test_a_build_that_no_machine_can_build_fails(client, fake_vbox, tmp_path):
    await machines(client, fake_vbox)
    client.settings.builds_file.write_text(yaml.safe_dump({
        "api": {"build_on": ["ghost", "office:builder"], "install_on": ["builder"],
                "script": str(build_script(tmp_path)), "output": "/out", "install": {"in_machine": "/mnt"}}}))
    listed = (await client.get("/api/builds", headers=auth())).json()["builds"]
    assert listed[0]["problems"] == ["build_on ghost: no machine of this OmniaCLI",
                                     "build_on builder on office: no link office",
                                     "install_on builder: a build machine",
                                     "build_on names machines of office, but sync names no shared space: "
                                     "its files do not reach them"]
    data = await wait_job(client, (await client.post("/api/builds/api/run", headers=auth())).json()["job"])
    assert data["status"] == "failed"
    assert data["error"] == ("no machine of build_on can build it: ghost: no such machine; "
                             "builder on office: there is no link office")
    assert (await client.post("/api/builds/nope/run", headers=auth())).status_code == 404
    assert (await client.post("/api/builds/api/run", headers=auth("dev"))).status_code == 403


async def test_a_stopped_build_stops_its_steps(client, fake_vbox, tmp_path):
    await machines(client, fake_vbox)
    data = fake_vbox()
    data["vms"][0]["scripts"]["/home/builder/long.sh"] = {"output": "long", "sleep": 30}
    fake_vbox(vms=data["vms"])
    client.settings.builds_file.write_text(yaml.safe_dump({
        "api": {"build_on": ["builder"], "script": {"program": str(build_script(tmp_path)), "args": ["one"]}}}))
    job = (await client.post("/api/builds/api/run", headers=auth())).json()["job"]
    await wait_for(tmp_path / "one.env", "the build script")
    token = {"Authorization": f"Bearer {env_of(tmp_path, 'one')['OMNIACLI_TOKEN']}"}
    step = (await client.post("/api/virtual-machines/builder/script", headers=token,
                              json={"script": "/home/builder/long.sh"})).json()["job"]
    for _ in range(200):
        if (await client.get(f"/api/jobs/{step}", headers=auth())).json()["status"] == "running":
            break
        await asyncio.sleep(0.05)
    await client.post(f"/jobs/{job}/stop", headers=auth(), follow_redirects=False)
    assert (await wait_job(client, job))["status"] == "stopped"
    assert (await wait_job(client, step))["status"] == "stopped"
    # the machine is free again
    resp = await client.post("/api/virtual-machines/builder/shutdown", headers=auth())
    assert resp.status_code == 200, resp.text
    json.dumps(resp.json())


async def test_build_command_line(client, fake_vbox, tmp_path):
    import argparse
    import io

    import httpx

    from omniacli import machinecli

    from .test_vbox import RELEASE_TOKEN

    await machines(client, fake_vbox)
    script = build_script(tmp_path)
    (tmp_path / "one.go").write_text("0")
    (tmp_path / "two.go").write_text("5")
    client.settings.builds_file.write_text(yaml.safe_dump({
        "api": {"build_on": ["builder"], "script": f"{script} one"},
        "bad": {"build_on": ["builder"], "script": f"{script} two"}}))

    async def omniacli(*argv):
        parser = argparse.ArgumentParser()
        machinecli.add_parser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["build", *argv])
        out, err = io.StringIO(), io.StringIO()
        async with httpx.AsyncClient(transport=client._transport, base_url="http://omniacli.test",
                                     headers={"Authorization": f"Bearer {RELEASE_TOKEN}"}) as c:
            code = await machinecli.run(c, args, out, err)
        return code, out.getvalue(), err.getvalue()

    code, out, _ = await omniacli("list")
    assert code == 0 and out.splitlines() == ["api\tidle\tbuilt on builder\tinstalled on none",
                                              "bad\tidle\tbuilt on builder\tinstalled on none"]
    code, out, _ = await omniacli("run", "api", "--wait")
    assert code == 0 and "--- builder builds it" in out
    code, out, err = await omniacli("run", "bad", "--wait")
    assert code == 1 and "exited with code 5" in err
    code, _, err = await omniacli("run", "nope")
    assert code == 2 and "No build nope" in err


async def test_an_install_that_fails_fails_the_build(client, fake_vbox, tmp_path):
    await machines(client, fake_vbox)
    script = build_script(tmp_path)
    for run in ("two", "three"):
        (tmp_path / f"{run}.go").write_text("0")
    install = {"in_machine": "/mnt/out", "installers": "*.exe"}
    client.settings.builds_file.write_text(yaml.safe_dump({
        "broken": {"build_on": ["builder"], "install_on": ["tester", "ghost", "office:tester"],
                   "script": f"{script} two", "output": str(tmp_path / "out"), "install": install},
        "empty": {"build_on": ["builder"], "install_on": ["tester"],
                  "script": f"{script} three --no-installer", "output": str(tmp_path / "out"), "install": install},
    }))
    data = await wait_job(client, (await client.post("/api/builds/broken/run", headers=auth())).json()["job"])
    assert data["status"] == "failed", data
    assert data["error"] == "built, but not installed on tester, ghost, office:tester"
    installs = data["result"]["installs"]
    assert installs["ghost"] == "not run: no such machine"
    assert installs["office:tester"] == "not run: a machine of a linked OmniaCLI does not install yet"
    assert installs["tester"].startswith("failed: /mnt/out/two.exe exited with 2"), installs
    # only what this build wrote: two.exe of the run before is not new
    data = await wait_job(client, (await client.post("/api/builds/empty/run", headers=auth())).json()["job"])
    assert data["status"] == "failed" and "wrote no installer (*.exe)" in data["error"], data


async def test_builds_defined_from_the_jobs_page(client, fake_vbox, tmp_path):
    data = fake_vbox()
    data["vms"][0].update(guest_user="builder", root_password="s3cret")
    data["vms"][1].update(booted=True)
    fake_vbox(vms=data["vms"])
    for body in ({"name": "builder", "type": "vbox_linux", "values": {"vm": "debian13"},
                  "guest_user": "builder", "guest_password": "s3cret"},
                 {"name": "tester", "type": "vbox_linux", "values": {"vm": "old"}}):
        assert (await client.post(SAVE, headers=auth(), json=body)).status_code == 200
    machines = (await client.get("/api/builds/machines", headers=auth())).json()
    assert [(m["name"], m["role"], m["account"]) for m in machines["machines"]] == [
        ("builder", "", "builder"), ("tester", "", "")]
    assert machines["machines"][1]["why"] == "no account saved: its commands cannot run"
    script = build_script(tmp_path)
    wizard = {"original": "", "name": "api", "label": "The api", "build_on": ["builder"], "install_on": ["tester"],
              "script": {"program": str(script), "args": "one 'a b'", "cwd": "", "timeout": 600},
              "output": str(tmp_path / "out"),
              "install": {"in_machine": "/mnt/out", "installers": "*.exe", "args": "/quiet", "timeout": 1200},
              "actions": {"before_build": "/bin/true", "after_install": {"script": "/opt/after.sh", "args": "-v"}}}
    resp = await client.post("/api/builds/save", headers=auth(), json=wizard)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True, "problems": [], "roles_given": ["builder", "tester"], "sent": []}
    stored = yaml.safe_load(client.settings.builds_file.read_text())["api"]
    assert stored["script"] == {"program": str(script), "args": ["one", "a b"], "timeout": 600}
    assert stored["install"] == {"in_machine": "/mnt/out", "installers": "*.exe", "args": ["/quiet"], "timeout": 1200}
    assert stored["actions"]["after_install"] == {"script": "/opt/after.sh", "args": ["-v"]}
    roles = yaml.safe_load(client.settings.virtual_machines_file.read_text())
    assert roles["builder"]["role"] == "build" and roles["tester"]["role"] == "test"

    for body, message in [({**wizard, "name": "a b"}, "a build's name"),
                          ({**wizard, "build_on": []}, "build_on names no machine"),
                          ({**wizard, "original": "ghost", "name": "x"}, "No build ghost"),
                          ({**wizard, "name": "api"}, "already exists")]:
        resp = await client.post("/api/builds/save", headers=auth(), json=body)
        assert resp.status_code in (400, 404) and message in resp.json()["error"], (body, resp.text)
    assert (await client.post("/api/builds/save", headers=auth("dev"), json=wizard)).status_code == 403

    # renamed
    resp = await client.post("/api/builds/save", headers=auth(), json={**wizard, "original": "api", "name": "api2"})
    assert resp.status_code == 200 and resp.json()["roles_given"] == []
    assert list(yaml.safe_load(client.settings.builds_file.read_text())) == ["api2"]

    page = (await client.get("/recipes", headers=auth())).text
    assert "<h1>Recipes</h1>" in page and 'data-build="api2"' in page and "never run" in page
    assert 'id="build-dialog"' in page
    # the runs: the machines to filter by, those defined too, before any job ran on them
    page = (await client.get("/jobs", headers=auth())).text
    assert '<select name="machine"' in page and '<option value="tester" >tester</option>' in page
    assert 'data-build="api2"' not in page and 'href="/recipes"' in page and 'href="/flows"' in page
    # a developer sees the runs only
    page = (await client.get("/jobs", headers=auth("dev"))).text
    assert "build-dialog" not in page and 'href="/recipes"' not in page
    assert (await client.get("/recipes", headers=auth("dev"))).status_code == 403
    assert (await client.get("/flows", headers=auth("dev"))).status_code == 403

    # the last run, with each machine's install
    (tmp_path / "one.go").write_text("0")
    job = (await client.post("/api/builds/api2/run", headers=auth())).json()["job"]
    data = await wait_job(client, job)
    row = (await client.get("/api/builds", headers=auth())).json()["builds"][0]
    assert row["last"]["id"] == job and row["last"]["status"] == data["status"]
    assert row["last"]["machine"] == "builder" and list(row["last"]["installs"]) == ["tester"]
    page = (await client.get("/recipes", headers=auth())).text
    assert f'href="/jobs/{job}" class="status {data["status"]}"' in page and "built on builder" in page

    assert (await client.post("/api/builds/ghost/delete", headers=auth())).status_code == 404
    assert (await client.post("/api/builds/api2/delete", headers=auth())).status_code == 200
    assert yaml.safe_load(client.settings.builds_file.read_text()) == {}


async def test_a_recipe_defined_from_the_jobs_page(client, fake_vbox):
    await machines(client, fake_vbox)
    # as the wizard sends it: the words of each line as lists, Windows paths as they are
    wizard = {"original": "", "name": "api-tray", "label": "api tray", "build_on": ["builder"],
              "install_on": [], "install": None, "actions": {},
              "repositories": {"api": {"url": "https://git.example.com/api.git", "branch": "2026",
                                       "dev_branches": ["dev_2026"]}},
              "venv": {"python": "C:\\Python312\\python.exe", "requirements": ["api/requirements_client.txt"]},
              "tools": [], "services": ["plm-build"],
              "steps": [{"script": "C:\\Windows\\System32\\cmd.exe",
                         "args": ["/c", "{sources}\\api\\Setup\\build_tray.bat"], "timeout": 7200}],
              "results": "*.exe", "publish": ""}
    resp = await client.post("/api/builds/save", headers=auth(), json=wizard)
    assert resp.status_code == 200, resp.text
    stored = yaml.safe_load(client.settings.builds_file.read_text())["api-tray"]
    assert "script" not in stored and "tools" not in stored and "publish" not in stored
    assert stored["steps"] == [{"script": "C:\\Windows\\System32\\cmd.exe",
                                "args": ["/c", "{sources}\\api\\Setup\\build_tray.bat"], "timeout": 7200}]
    row = next(b for b in (await client.get("/api/builds", headers=auth())).json()["builds"] if b["name"] == "api-tray")
    assert row["problems"] == [] and row["services"] == ["plm-build"]
    page = (await client.get("/recipes", headers=auth())).text
    assert 'data-build="api-tray"' in page and 'data-build-run="production"' in page
    # a script and a recipe together are refused
    resp = await client.post("/api/builds/save", headers=auth(),
                             json={**wizard, "name": "both", "script": {"program": "/bin/true"}})
    assert resp.status_code == 400 and "not both" in resp.json()["error"]


async def test_a_recipe_is_built_in_a_windows_machine(client, fake_vbox, tmp_path, monkeypatch):
    """The sources exported, the machine started with the builds' folder on
    W:, the virtualenv made and filled, the steps run with their places,
    the results published and installed."""
    from .test_buildsources import remotes
    base = remotes(tmp_path, monkeypatch)
    data = fake_vbox()
    data["vms"][0].update(guest_user="uomnia", root_password="s3cret", scripts={
        "C:\\Windows\\System32\\cmd.exe": {"output": "sources"},
        "C:\\Python312\\python.exe": {"output": "venv made"},
        "C:\\omniacli\\venvs\\api-tray\\Scripts\\python.exe": {"output": "Requirement already satisfied"},
        "C:\\tools\\make.exe": {"output": "compiled", "creates_last_arg": True}})
    data["vms"][1].update(booted=True, guest_user="root", root_password="x",
                          scripts={f"/mnt/pub/dev_Tray_{datetime.date.today().year}.1.2.exe":
                                   {"output": "installed"}})
    fake_vbox(vms=data["vms"])
    for body in ({"name": "builder", "type": "vbox_windows", "values": {"vm": "debian13", "settle": 0},
                  "guest_user": "uomnia", "guest_password": "s3cret"},
                 {"name": "tester", "type": "vbox_linux", "role": "test", "values": {"vm": "old"},
                  "guest_user": "root", "guest_password": "x"}):
        assert (await client.post(SAVE, headers=auth(), json=body)).status_code == 200
    publish = tmp_path / "published"
    recipe = {
        "build_on": ["builder"], "install_on": ["tester"],
        "repositories": {"api": {"url": "https://git.example.com/api.git", "branch": "2026",
                                 "dev_branches": ["dev_2026"]}},
        "venv": {"python": "C:\\Python312\\python.exe", "requirements": ["api/README"]},
        "env": {"API_VENV": "{venv}", "API_OUT": "{work}\\tray"},
        "steps": [{"script": "C:\\tools\\make.exe", "label": "compile",
                   "args": ["{sources}\\api\\README", "{python}", "{output}\\app-setup.exe"]}],
        "results": "*.exe", "publish": str(publish), "product": "Tray",
        "upload": {"develop": "site:candidate"}, "inputs": {"bridge": "pycombridge"},
        "install": {"in_machine": "/mnt/pub"}}
    client.settings.builds_file.write_text(yaml.safe_dump({"api-tray": recipe}))
    bridge_version = bridge_built(client.settings.builds_dir, tmp_path / "bridge")
    # a develop build uploads to site:candidate: first there is no such destination
    data = await wait_job(client, (await client.post("/api/builds/api-tray/run", headers=auth(),
                                                     json={"kind": "develop"})).json()["job"])
    assert data["status"] == "failed" and "no upload destination site" in data["error"], data
    rows = (await client.get("/api/builds", headers=auth())).json()["builds"]
    assert "upload of a develop build: no upload destination site" in rows[0]["problems"]
    site = {"protocol": "https", "host": "dl.example.com", "username": "up", "password": "pw", "channels": [
        {"channel": "candidate", "path": "/upload", "download": "https://dl.example.com/candidate"}]}
    resp = await client.post("/api/objects/destination/save", headers=auth(), json={
        "original": "", "name": "site", "data": site})
    assert resp.status_code == 200, resp.text
    sent = []

    async def upload(job, uploads_file, dest, channel, file, name):
        sent.append((dest.name, channel, file.read_text(), name))
        job.log(f"--- upload {name}")
        return {"destination": dest.name, "channel": channel, "name": name, "size": 1, "url": "u", "checked": True}
    from omniacli import uploads
    monkeypatch.setattr(uploads, "upload", upload)
    resp = await client.post("/api/objects/destination/site/delete", headers=auth())
    assert resp.status_code == 400 and "recipe api-tray: site:candidate" in resp.json()["error"]
    # nor is it renamed, or without the channel it uploads to
    for name, more in (("other", {}), ("site", {"channels": [{"channel": "stable", "path": "/s"}]})):
        resp = await client.post("/api/objects/destination/save", headers=auth(), json={
            "original": "site", "name": name, "data": {**site, **more}})
        assert resp.status_code == 400 and "uploads to site:candidate" in resp.json()["error"]

    data = await wait_job(client, (await client.post("/api/builds/api-tray/run", headers=auth(),
                                                     json={"kind": "develop"})).json()["job"])
    assert data["status"] == "success", "\n".join(data["lines"])
    assert data["title"] == "Build api-tray (develop)" and data["result"]["kind"] == "develop"
    # the published file uploaded under its name, before installing
    year = datetime.date.today().year
    assert sent == [("site", "candidate", "made in the guest\n", f"dev_Tray_{year}.1.2.exe")]
    assert data["result"]["uploaded"][0]["name"] == f"dev_Tray_{year}.1.2.exe"
    assert "upload" in [s["id"] for s in data["result"]["progress"]["steps"]]
    assert data["result"]["sources"]["api"]["branch"] == "dev_2026"
    assert data["result"]["results"] == ["app-setup.exe"] and data["result"]["installs"] == {"tester": "ok"}
    # the input: pycombridge's develop build, in {inputs}\bridge, kept in the history
    inputs = client.settings.builds_dir / "vm" / "api-tray" / "inputs"
    assert (inputs / "bridge" / "dev_PyComBridge.exe").read_text() == "the bridge\n"
    assert [(i["name"], i["version"]) for i in data["result"]["inputs"]] == [("bridge", bridge_version)]
    assert data["result"]["progress"]["steps"][0]["id"] == "inputs"
    assert any(f"--- input bridge: pycombridge {bridge_version} (develop): dev_PyComBridge.exe" in line
               for line in data["lines"])
    rows = (await client.get("/api/builds", headers=auth())).json()["builds"]
    assert "input bridge: no recipe pycombridge" in rows[0]["problems"]
    # what it built tagged <stage>_<product>_<version>, pushed, and kept in the history
    tag = f"dev_Tray_{year}.1.2"
    assert data["result"]["tagged"] == tag
    assert sh("git", "-C", str(base / "api.git"), "rev-parse", f"{tag}^{{commit}}") == \
        data["result"]["sources"]["api"]["commit"]
    assert any(f"api: {data['result']['sources']['api']['commit']} tagged {tag}" in line for line in data["lines"])
    history = (await client.get("/api/builds/api-tray/history", headers=auth())).json()["builds"]
    assert history[0]["tagged"] == tag and history[0]["inputs"][0]["recipe"] == "pycombridge"
    # published under the name of its kind; installed by that name
    year = datetime.date.today().year
    assert sorted(p.name for p in publish.iterdir()) == [f"dev_Tray_{year}.1.2.exe"]
    assert (publish / f"dev_Tray_{year}.1.2.exe").read_text() == "made in the guest\n"
    assert data["result"]["published"] == [str(publish / f"dev_Tray_{year}.1.2.exe")]
    assert any(f"published in {publish}: app-setup.exe as dev_Tray_{year}.1.2.exe" in line for line in data["lines"])
    assert fake_vbox()["vms"][1]["ran"] == [[f"/mnt/pub/dev_Tray_{year}.1.2.exe"]]
    vm = fake_vbox()["vms"][0]
    builds_vm = client.settings.builds_dir / "vm"
    assert {"name": "omniacli-builds", "path": str(builds_vm), "automount": True,
            "mount_point": "W:", "readonly": False} in vm["shared_folders"]
    assert vm["ran"] == [
        ["C:\\Windows\\System32\\cmd.exe", "/c", "dir", "/b", "W:\\api-tray\\sources"],
        ["C:\\Python312\\python.exe", "-m", "venv", "C:\\omniacli\\venvs\\api-tray"],
        ["C:\\omniacli\\venvs\\api-tray\\Scripts\\python.exe", "-m", "pip", "install",
         "--disable-pip-version-check", "-r", "W:\\api-tray\\sources\\api\\README"],
        ["C:\\tools\\make.exe", "W:\\api-tray\\sources\\api\\README",
         "C:\\omniacli\\venvs\\api-tray\\Scripts\\python.exe", "W:\\api-tray\\output\\app-setup.exe"]]
    year = datetime.date.today().year
    assert data["result"]["version"] == f"{year}.1.2"
    assert vm["envs"] == [["C:\\tools\\make.exe", "API_OUT=W:\\api-tray\\work\\tray",
                           "API_VENV=C:\\omniacli\\venvs\\api-tray", f"OMNIA_BUILD_VERSION={year}.1.2"]]
    assert (builds_vm / "api-tray" / "sources" / "api" / "sub" / "new.py").is_file()
    assert any("--- step 1: compile" in line for line in data["lines"])

    # production ({"test": false} before the kinds): the candidate branch
    # merged into 2026 (there is none yet: nothing merged); output emptied
    # first, so a step that makes nothing fails
    vm["scripts"]["C:\\tools\\make.exe"] = {"output": "nothing made"}
    fake_vbox(vms=[vm, *fake_vbox()["vms"][1:]])
    # a production build takes pycombridge's production build: none yet
    data = await wait_job(client, (await client.post("/api/builds/api-tray/run", headers=auth(),
                                                     json={"test": False})).json()["job"])
    assert data["status"] == "failed" and "no successful production build of pycombridge" in data["error"], data
    bridge_built(client.settings.builds_dir, tmp_path / "bridge", "production")
    data = await wait_job(client, (await client.post("/api/builds/api-tray/run", headers=auth(),
                                                     json={"test": False})).json()["job"])
    assert data["status"] == "failed" and "made no result (*.exe)" in data["error"], data
    assert (inputs / "bridge" / "prod_PyComBridge.exe").is_file() and not (inputs / "bridge" / "dev_PyComBridge.exe").exists()
    assert data["result"]["sources"]["api"]["branch"] == "2026" and data["result"]["kind"] == "production"
    assert "merged" not in data["result"]["sources"]["api"]
    assert any("api: no branch 2026_candidate (skipped)" in line for line in data["lines"])
    resp = await client.post("/api/builds/api-tray/run", headers=auth(), json={"kind": "release"})
    assert resp.status_code == 400 and "develop, test, production" in resp.json()["error"]

    # the machine does not see W: (running before the folder was attached)
    vm = fake_vbox()["vms"][0]
    vm["scripts"]["C:\\Windows\\System32\\cmd.exe"] = {"output": "File Not Found", "exit": 1}
    fake_vbox(vms=[vm, *fake_vbox()["vms"][1:]])
    data = await wait_job(client, (await client.post("/api/builds/api-tray/run", headers=auth())).json()["job"])
    assert data["status"] == "failed" and "does not see W:\\api-tray\\sources" in data["error"], data
    assert data["title"] == "Build api-tray (develop)"

    # every build kept with its version, failed ones too: never the same number twice
    history = (await client.get("/api/builds/api-tray/history", headers=auth())).json()["builds"]
    assert [(h["version"], h["kind"], h["status"]) for h in history] == [
        (f"{year}.1.5", "develop", "failed"), (f"{year}.1.4", "production", "failed"),
        (f"{year}.1.3", "production", "failed"), (f"{year}.1.2", "develop", "success"),
        (f"{year}.1.1", "develop", "failed")]
    first = history[-2]
    assert first["machine"] == "builder" and first["sources"]["api"]["branch"] == "dev_2026"
    made = publish / f"dev_Tray_{year}.1.2.exe"
    assert first["published"] == [str(made)]
    assert first["files"] == [{"name": "app-setup.exe", "size": made.stat().st_size,
                               "sha256": hashlib.sha256(made.read_bytes()).hexdigest()}]
    assert first["published"] == [str(made)] and "made no result" in history[1]["error"]
    # each phase of a build kept with its time; the next build on that machine expects it
    assert [p["id"] for p in first["phases"]] == ["inputs", "sources", "machine", "venv", "step1", "publish", "upload", "install"]
    assert all(p["seconds"] >= 0 for p in first["phases"]) and first["phases"][4]["label"] == "compile"
    assert "no successful build on builder yet" in "\n".join(
        (await client.get(f"/api/jobs/{first['job']}", headers=auth())).json()["lines"])
    third = (await client.get(f"/api/jobs/{history[0]['job']}", headers=auth())).json()
    assert "--- expected on builder: about" in "\n".join(third["lines"])
    assert [s.get("expected") is not None for s in third["result"]["progress"]["steps"]] == [True] * 8
    page = (await client.get("/recipes", headers=auth())).text
    assert f"Versions: last {year}.1.5" in page and f">{year}.1.2</a>" in page
    # a recipe of its own is numbered here: a version given is refused
    resp = await client.post("/api/builds/api-tray/run", headers=auth(), json={"version": f"{year}.1.9"})
    assert resp.status_code == 400 and "numbers its own builds" in resp.json()["error"]
    assert (await client.get("/api/builds/x%2Fy/history", headers=auth())).status_code == 404


async def test_a_recipe_built_by_a_linked_omniacli(fake_vbox, tmp_path, monkeypatch):
    """A recipe here with build_on office:builder: sent there on save, the
    builds' credential sent after Send and again when it changes, the build
    run there and followed here, its results back here and published."""
    import httpx
    from omniacli import gitcredentials, linkcopy
    from omniacli.app import create_app
    from omniacli.auth import hash_token
    from omniacli.config import parse_settings

    from .conftest import USER_HASH, BasicAsSession
    from .test_buildsources import remotes

    monkeypatch.setattr(linkcopy, "POLL_EVERY", 0.02)
    base = remotes(tmp_path, monkeypatch)
    data = fake_vbox()
    data["vms"][0].update(guest_user="uomnia", root_password="s3cret", scripts={
        "C:\\Windows\\System32\\cmd.exe": {"output": "sources"},
        "C:\\tools\\make.exe": {"output": "compiled", "creates_last_arg": True}})
    fake_vbox(vms=data["vms"])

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
    publish = tmp_path / "published"
    recipe = {"original": "", "name": "api-tray", "label": "api tray", "build_on": ["office:builder"],
              "install_on": [], "install": None, "actions": {},
              "repositories": {"api": {"url": "https://git.example.com/api.git", "branch": "2026",
                                       "dev_branches": ["dev_2026"]}},
              "steps": [{"script": "C:\\tools\\make.exe", "args": ["{output}\\app-setup.exe"]}],
              "results": "*.exe", "publish": str(publish), "inputs": {"bridge": "pycombridge"}}
    bridge_built(here_settings.builds_dir, tmp_path / "bridge")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(there_app)),
                                 base_url="http://there.test") as there, \
            httpx.AsyncClient(transport=httpx.ASGITransport(app=BasicAsSession(here_app)),
                              base_url="http://omniacli.test") as here:
        h = auth() | {"Origin": "http://omniacli.test"}
        t = auth() | {"Origin": "http://there.test"}
        resp = await there.post(SAVE, headers=t, json={
            "name": "builder", "type": "vbox_windows", "values": {"vm": "debian13", "settle": 0},
            "guest_user": "uomnia", "guest_password": "s3cret"})
        assert resp.status_code == 200, resp.text
        resp = await here.post("/api/credentials/save", headers=h, json={
            "kind": "builds", "name": "omniacli", "host": "git.example.com", "username": "me", "token": "t1"})
        assert resp.status_code == 200

        # a machine here with the name of the one there gets no role from it
        resp = await here.post(SAVE, headers=h, json={
            "name": "builder", "type": "vbox_windows", "values": {"vm": "debian13", "settle": 0},
            "guest_user": "uomnia", "guest_password": "s3cret"})
        assert resp.status_code == 200, resp.text
        # saved here: sent there, kept by the link; the credential waits for Send
        resp = await here.post("/api/builds/save", headers=h, json=recipe)
        assert resp.status_code == 200, resp.text
        assert resp.json()["roles_given"] == []
        assert resp.json()["sent"] == ["--- the recipe api-tray sent to office (changed there)"]
        kept = yaml.safe_load(there_settings.builds_file.read_text())["api-tray"]
        assert kept["kept_by"] == "office" and kept["build_on"] == ["builder"] and "publish" not in kept
        row = (await here.get("/api/builds", headers=h)).json()["builds"][0]
        assert row["send"] == [{"link": "office", "host": "git.example.com"}]
        assert gitcredentials.BUILDS_SCOPE not in gitcredentials.load(there_settings.credentials_file)
        page = (await there.get("/recipes", headers=t)).text
        assert "sent by the link office" in page
        # there, it is not changed from its page, nor taken by another link's recipe
        resp = await there.post("/api/builds/save", headers=t, json={**recipe, "original": "api-tray",
                                                                       "build_on": ["builder"]})
        assert resp.status_code == 400 and "kept by the link office" in resp.json()["error"]
        resp = await there.post("/api/builds/api-tray/linked", headers=t, json=builds_linked(recipe))
        assert resp.status_code == 400 and "Only a linked OmniaCLI" in resp.json()["error"]

        resp = await here.post("/api/builds/credentials/send", headers=h,
                               json={"link": "office", "host": "git.example.com"})
        assert resp.status_code == 200, resp.text
        there_creds = gitcredentials.load(there_settings.credentials_file)[gitcredentials.BUILDS_SCOPE]
        assert there_creds["git.example.com"].token == "t1"
        assert (await here.get("/api/builds", headers=h)).json()["builds"][0]["send"] == []
        assert "t1" not in (conf / "builds_links.yaml").read_text()

        # the token changes here: the run sends it again, then builds there
        await here.post("/api/credentials/save", headers=h, json={
            "kind": "builds", "name": "omniacli", "host": "git.example.com", "username": "me", "token": "t2"})
        job = (await here.post("/api/builds/api-tray/run", headers=h, json={"test": True})).json()["job"]
        data = await wait_job(here, job)
        log = "\n".join(data["lines"])
        assert data["status"] == "success", log
        assert "the builds' credential of git.example.com changed here: sent again to office" in log
        assert gitcredentials.load(there_settings.credentials_file)[gitcredentials.BUILDS_SCOPE][
            "git.example.com"].token == "t2"
        assert "  office: " in log and "--- step 1" in log and "t2" not in log
        assert data["result"]["machine"] == "office:builder" and data["result"]["results"] == ["app-setup.exe"]
        # the input sent there, in its inputs folder; only that link sends them
        there_inputs = there_settings.builds_dir / "vm" / "api-tray" / "inputs"
        assert (there_inputs / "bridge" / "dev_PyComBridge.exe").read_text() == "the bridge\n"
        assert "--- input bridge: dev_PyComBridge.exe to office" in log
        assert "inputs" not in kept
        resp = await there.post("/api/builds/api-tray/inputs/clear", headers=t)
        assert resp.status_code == 400 and "Only the linked OmniaCLI" in resp.json()["error"]
        # tagged there, by the OmniaCLI that fetched the sources, with the
        # name made here (no product: the recipe's name)
        tag = f"dev_api-tray_{datetime.date.today().year}.1.1"
        assert data["result"]["tagged"] == tag
        assert sh("git", "-C", str(base / "api.git"), "rev-parse", f"{tag}^{{commit}}") == \
            data["result"]["sources"]["api"]["commit"]
        # numbered here, built there with that version, kept in both histories
        year = datetime.date.today().year
        assert data["result"]["version"] == f"{year}.1.1"
        assert data["result"]["remote"]["link"] == "office"
        there_job = data["result"]["remote"]["job"]
        there_data = (await there.get(f"/api/jobs/{there_job}", headers=t)).json()
        assert there_data["result"]["version"] == f"{year}.1.1"
        assert f"OMNIA_BUILD_VERSION={year}.1.1" in fake_vbox()["vms"][0]["envs"][-1]
        assert [(h["version"], h["status"], h.get("numbered_by")) for h in
                (await there.get("/api/builds/api-tray/history", headers=t)).json()["builds"]] == [
            (f"{year}.1.1", "success", "office")]
        mine = (await here.get("/api/builds/api-tray/history", headers=h)).json()["builds"]
        assert [(e["version"], e["status"]) for e in mine] == [(f"{year}.1.1", "success")]
        # the phases there followed here, then the download and the publish here
        # (a phase there shorter than a look at it is not seen here)
        ids = [p["id"] for p in mine[0]["phases"]]
        assert ids[-2:] == ["download", "publish"] and set(ids) <= {"inputs", "sources", "machine", "step1", "download",
                                                                    "publish"}
        assert data["result"]["progress"]["steps"][-2]["where"] == "office → here"
        assert mine[0]["files"][0]["name"] == "app-setup.exe" and mine[0]["remote"]["job"] == there_job
        # there, a recipe the link numbers does not run without its version
        resp = await there.post("/api/builds/api-tray/run", headers=t, json={"test": True})
        assert resp.status_code == 400 and "which numbers its builds" in resp.json()["error"]
        # a tag that is not this build's is refused
        resp = await there.post("/api/builds/api-tray/run", headers=t,
                                json={"version": f"{year}.1.9", "tag": f"prod_api-tray_{year}.1.9"})
        assert resp.status_code == 400 and "is not the tag of a develop build" in resp.json()["error"]
        resp = await there.post("/api/builds/api-tray/run", headers=t,
                                json={"version": f"{year}.1.9", "tag": "dev_x_2026.1.8"})
        assert resp.status_code == 400
        # the same version twice is refused
        resp = await there.post("/api/builds/api-tray/run", headers=t, json={"version": f"{year}.1.1"})
        again = await wait_job(there, resp.json()["job"])
        assert again["status"] == "failed" and f"already has a build {year}.1.1" in again["error"]
        assert data["result"]["sources"]["api"]["branch"] == "dev_2026"
        assert (publish / "app-setup.exe").read_text() == "made in the guest\n"
        assert (here_settings.builds_dir / "vm" / "api-tray" / "output" / "app-setup.exe").is_file()
        # the sources were exported there, not here
        assert not (here_settings.builds_dir / "vm" / "api-tray" / "sources").exists()
        assert (there_settings.builds_dir / "vm" / "api-tray" / "sources" / "api").is_dir()

        # a result there is reached by its name only
        bad = await there.get("/api/builds/api-tray/results/..%2Fsources", headers=t)
        assert bad.status_code == 404


def bridge_built(builds_dir, publish, kind="develop"):
    """A build of the recipe pycombridge in its history, of that kind, with
    <dev|prod>_PyComBridge.exe published: its version."""
    from omniacli import buildhistory, buildsources
    publish.mkdir(parents=True, exist_ok=True)
    made = publish.parent / "bridge-made" / "PyComBridge-1.1.20-x64.exe"
    made.parent.mkdir(parents=True, exist_ok=True)
    made.write_text("the bridge\n")
    name = f"{buildsources.TAG_PREFIX[kind]}_PyComBridge.exe"
    (publish / name).write_text("the bridge\n")
    version = buildhistory.start(builds_dir, "pycombridge", "job", kind)
    buildhistory.finish(builds_dir, "pycombridge", version, "success", {"published": [str(publish / name)]},
                        files=[made])
    return version


def builds_linked(recipe):
    from omniacli import builds
    return builds.linked_recipe(builds.parse_build(recipe["name"], {
        k: v for k, v in recipe.items() if k in builds.KEYS and v not in (None, "", [], {})}), "builder")


async def test_omniacli_build_run_sends_the_kind():
    """omniacli build run: develop by default, --kind test or production,
    --production the same as --kind production."""
    import argparse
    import io
    import json

    import httpx

    from omniacli import machinecli

    sent = []

    def answer(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"job": "j1"})

    for argv, kind in ((["run", "api"], "develop"), (["run", "api", "--kind", "test"], "test"),
                       (["run", "api", "--production"], "production"),
                       (["run", "api", "--kind", "production"], "production")):
        parser = argparse.ArgumentParser()
        machinecli.add_parser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["build", *argv])
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://omniacli.test") as c:
            assert await machinecli.run(c, args, io.StringIO(), io.StringIO()) == 0
        assert sent[-1] == {"kind": kind}, argv
