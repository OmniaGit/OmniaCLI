"""A build run as a job (app.run_build): a free build machine taken and
held, the build script run on this host with its own token, its steps on
that machine only, the machine let go at the end."""

import asyncio
import json

import yaml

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
    await wait_for(tmp_path / "one.env", "the build script")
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
                                     "install_on builder: a build machine"]
    data = await wait_job(client, (await client.post("/api/builds/api/run", headers=auth())).json()["job"])
    assert data["status"] == "failed"
    assert data["error"] == ("no machine of build_on can build it: ghost: no such machine; "
                             "builder on office: a machine of a linked OmniaCLI does not build yet")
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
