# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AD-016 slice 6, «Il ripristino altrove» (§16.6): a copy off site of a machine that does not answer made a new
instance on another machine. The central panel opens the facts of the copy with the credentials it keeps and sends
them to the machine chosen, whose internal route (its admin link only, 404 through the proxy) makes the plan from
them, nothing in its import area; the creation carries the destination whole in the body, kept in the job's memory
only: the job's first step brings the copy from the destination, checks its SHA-256 against the facts, then the
steps of today; destinations.yaml of the machine unchanged byte for byte, no secret by value in its files, its jobs
or its access log; a restart of the machine in the middle fails the job «Try again from the central panel»; every
use in the access log with on_behalf; REST and MCP together."""

import asyncio
import hashlib
import json
import shutil
import tempfile
from pathlib import Path

import httpx
import pytest

pytest.importorskip("mcp")  # the restore code is MCP's restore_new_instance

from omniacli import apiv1, destinations, jobs as jobs_mod, offsiterestore, pullcrypto  # noqa: E402
from omniacli.config import LinkTarget, Workspace  # noqa: E402
from omniacli.jobs import JobFailed  # noqa: E402

from .test_mcp import HEADERS as MCP_HEADERS, call  # noqa: E402
from .test_mcp_restore import backup_zip, restoring  # noqa: E402,F401
from .test_offsite_central import ADMIN, CENTRAL_LINK_TOKEN, POST, link_headers, machine_get, pair  # noqa: E402,F401
from .test_offsite_stopped import BACKUP, stopped  # noqa: E402,F401

assert pair and stopped and restoring
FILE = "scheduled_srv_20261129_030000.zip"


@pytest.fixture
async def elsewhere(restoring, stopped, tmp_path, monkeypatch):  # noqa: F811
    """lab4 stopped (machine.test refuses every connection), its copy of an Odoo 20 backup in sftp-a with its facts;
    the machine that receives is recv (recv.test, an admin link of the central panel), with workspace acme (storage,
    the template of Odoo 20). The copy is brought by a fake of destinations.fetch that reads the remote with the key
    the request carried."""
    pair = stopped
    m = pair.m
    m.workspaces["acme"] = Workspace("acme", "ACME", servers=["srv"], storage="main",
                                     limits={"disk_gb": 10, "instances": 5})
    body = backup_zip(tmp_path / "b.zip").read_bytes()
    pair.backup = body
    pair.remote.put(pair.found["sftp-a"], pair.machine_id, file=FILE, content=body, facts_of={
        "file": FILE, "odoo": "20.0", "major": 20, "database": "Acme_Prod", "filestore": True, "dump": "zip",
        "unpacked": 4096, "extensions": [], "modules": ["acme_private", "base", "web", "web_responsive"]})
    pair.central.link_targets["recv"] = LinkTarget("recv", "http://recv.test", CENTRAL_LINK_TOKEN)
    pair.machine.answer.clear()
    asgi = pair.machine.asgi
    pair.down = {"machine.test"}

    async def routed(request):
        pair.machine.asked.append((request.url.path, dict(request.headers)))
        if request.url.host in pair.down:
            raise httpx.ConnectError("Connection refused")
        return await asgi.handle_async_request(request)
    monkeypatch.setattr(pair.machine, "handle_async_request", routed)
    pair.fetched = []
    pair.hold = None

    async def fetch(job, dest, folder, name, local_dir, said=""):
        pair.fetched.append({"dest": dest, "folder": folder, "name": name, "local_dir": local_dir})
        if pair.hold is not None:
            await pair.hold.wait()
        source = pair.remote.file(dest, folder, name)
        if not source.is_file():
            raise JobFailed(f"{name}: not found in {said}")
        local_dir.mkdir(parents=True, exist_ok=True)
        target = local_dir / name[:-len(destinations.SUFFIX)]
        pullcrypto.decrypt_file(pullcrypto.parse_key(dest.key), destinations.CONTEXT, source, target)
        return target
    monkeypatch.setattr(destinations, "fetch", fetch)
    pair.yaml_before = m.destinations_file.read_bytes()
    yield pair


def plan_params(**more) -> str:
    query = {"link": "lab4", "destination": "sftp-a", "server": "srv", "role": "production", "file": FILE, **more}
    return "/api/offsite-restore?" + "&".join(f"{k}={v}" for k, v in query.items())


async def job_of(pair, job_id) -> dict:
    for _ in range(300):
        job = pair.machine_app.state.jobs.get(job_id)
        if job is not None and job.finished_flag:
            return {"status": job.status, "error": job.error, "lines": job.lines, "result": job.result}
        await asyncio.sleep(0.02)
    raise AssertionError("the job did not end")


def receiver_files(pair) -> str:
    """Every file of the machine that receives but its destinations.yaml (the same machine in the tests: it holds
    them for its own copies, and stays byte for byte), read as text."""
    root = pair.m.jobs_dir.parent
    central = pair.central.jobs_dir.parent
    found = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path != pair.m.destinations_file and central not in path.parents \
                and pair.remote.root not in path.parents:
            found.append(f"{path}\n" + path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(found)


async def test_the_plan_from_the_facts_nothing_in_the_import_area(elsewhere):
    imports = elsewhere.m.backup_dir / ".imports"
    loop = asyncio.get_running_loop()
    start = loop.time()
    resp = await elsewhere.get(plan_params(), headers=ADMIN)
    took = loop.time() - start
    assert resp.status_code == 200, resp.text
    data = resp.json()
    # every other machine asked: recv can hold it and is chosen; lab4dev's link is not admin there
    assert data["target"] == "recv" and took < 3
    assert {t["name"]: bool(t["why"]) for t in data["targets"]} == {"recv": False, "lab4dev": True}
    plan = data["plan"]
    assert plan["odoo"] == "20.0" and plan["new_instance"]["template"] == "odooplm-20"
    assert plan["installed_modules"] == 4 and plan["missing_modules"]["in_oca"][0]["repository"] == "web"
    assert [w["name"] for w in plan["workspaces"]] == ["acme"] and plan["instance"] == "acme-prod"
    # the room counts the encrypted copy too: 4 × unpacked + the copy
    assert plan["room"]["needed_gb"] == round((4 * 4096 + len(elsewhere.backup)) / 2 ** 30, 1)
    # nothing brought, nothing in the import area
    assert elsewhere.fetched == [] and not (imports.exists() and any(imports.rglob("*")))
    # the use of the credentials kept (the facts read) in the central's access log; the plan in the machine's
    log = json.dumps(elsewhere.app.state.access_log.recent())
    assert "its facts sent for a plan to lab4dev, recv, recv chosen" in log and '"on_behalf": "admin"' in log
    there = json.dumps(elsewhere.machine_app.state.access_log.recent())
    assert f"{FILE} of lab4 (srv/production) from sftp-a: planned from its facts" in there
    for text in (resp.text, log, there):
        assert not any(s in text for s in elsewhere.secrets)


async def test_create_brings_the_copy_from_the_destination_and_keeps_nothing(elsewhere, restoring):
    resp = await elsewhere.post("/api/offsite-restore", headers=POST, json={
        "link": "lab4", "destination": "sftp-a", "server": "srv", "role": "production", "file": FILE,
        "target": "recv", "workspace": "acme", "name": "back", "add_repositories": True, "allow_missing": True})
    assert resp.status_code == 200, resp.text
    made = resp.json()
    assert made["server"] == "acme-back" and made["url"] == f"/links/recv/jobs/{made['job']}"
    job = await job_of(elsewhere, made["job"])
    assert job["status"] == "success", job
    # the first step brings it from sftp-a, with the destination the request carried (its key opens the copy)
    steps = [line.split(" ", 1)[1] for line in job["lines"] if " --- " in line]
    assert steps[0] == "--- Bring the backup from sftp-a"
    assert any("its SHA-256 is the one of its facts" in line for line in job["lines"])
    given = elsewhere.fetched[0]
    assert given["dest"].settings["pass"] == elsewhere.secrets[0] and given["name"] == FILE + destinations.SUFFIX
    assert given["local_dir"].name.startswith(offsiterestore.FOLDER_PREFIX)
    # then today's steps: the instance made, the file restored into it; the folder of the copy gone
    assert restoring["made"] == ["back"] and restoring["restore"][-1][0] == "acme-back/production"
    assert not given["local_dir"].exists()
    # destinations.yaml unchanged byte for byte, no secret by value in the files, jobs and logs of the machine
    assert elsewhere.m.destinations_file.read_bytes() == elsewhere.yaml_before
    files = receiver_files(elsewhere)
    assert files and not [f.split("\n", 1)[0] for f in files.split("\n/") if any(s in f for s in elsewhere.secrets)]
    assert "if_interrupted" not in json.dumps(job["result"])
    # the access logs: the central's (who, from which machine, to which), the machine's (the link, on_behalf, where)
    log = json.dumps(elsewhere.app.state.access_log.recent())
    assert f"srv/production/{FILE} of lab4 from sftp-a: restored on recv by its job {made['job']}" in log
    there = [e for e in elsewhere.machine_app.state.access_log.recent() if "brings it from sftp-a" in e.get("detail", "")]
    assert there and there[-1]["on_behalf"] == "admin" and there[-1]["kind"] == "link"


async def test_a_copy_changed_fails_before_any_instance(elsewhere, restoring):
    # its facts say another SHA-256: the copy brought is refused, nothing made, the name free again
    elsewhere.remote.put(elsewhere.found["sftp-a"], elsewhere.machine_id, file=FILE, content=elsewhere.backup,
                         facts_of={"file": FILE, "major": 20, "sha256": "0" * 64})
    resp = await elsewhere.post("/api/offsite-restore", headers=POST, json={
        "link": "lab4", "destination": "sftp-a", "server": "srv", "file": FILE, "target": "recv",
        "workspace": "acme", "name": "bad", "allow_missing": True})
    assert resp.status_code == 200, resp.text
    job = await job_of(elsewhere, resp.json()["job"])
    assert job["status"] == "failed" and "SHA-256 or its size is not the one of its facts" in job["error"]
    assert restoring["made"] == [] and "acme-bad" not in elsewhere.m.workspaces["acme"].servers
    assert not any((elsewhere.m.backup_dir / ".imports").rglob("*.zip"))


async def test_a_restart_of_the_machine_in_the_middle_fails_the_job(elsewhere):
    elsewhere.hold = asyncio.Event()
    resp = await elsewhere.post("/api/offsite-restore", headers=POST, json={
        "link": "lab4", "destination": "sftp-a", "server": "srv", "file": FILE, "target": "recv",
        "workspace": "acme", "name": "mid", "allow_missing": True})
    job_id = resp.json()["job"]
    for _ in range(100):
        if elsewhere.fetched:
            break
        await asyncio.sleep(0.02)
    assert elsewhere.fetched
    # OmniaCLI restarted there: the jobs read again from their files
    again = jobs_mod.JobManager(elsewhere.m.jobs_dir)
    job = again.get(job_id)
    assert job.status == "failed" and "Try again from the central panel" in job.error
    assert "if_interrupted" not in job.result
    # the sweep of the import area leaves the folder of a job running, and takes the one of a job ended
    folder = elsewhere.fetched[0]["local_dir"]
    (folder / "part.zip").write_bytes(b"x")
    elsewhere.machine_app.state.imports_swept()
    assert folder.exists()
    elsewhere.machine_app.state.jobs.get(job_id).status = "failed"
    assert f"acme/{folder.name}" in elsewhere.machine_app.state.imports_swept() and not folder.exists()
    # the name the workspace kept for it is freed at the start after the restart: the same name may be asked again
    assert job.result.get("reserved") == "acme-mid" and "acme-mid" in elsewhere.m.workspaces["acme"].servers
    running = elsewhere.machine_app.state.jobs
    running.jobs[job_id] = job
    assert await elsewhere.machine_app.state.offsite_restore_freed() == ["acme-mid"]
    assert "acme-mid" not in elsewhere.m.workspaces["acme"].servers and "reserved" not in job.result
    elsewhere.hold.set()


async def test_the_internal_route_answers_the_central_admin_link_only(elsewhere):
    body = {"file": FILE, "facts": {"file": FILE}, "origin": {"server": "srv", "role": "production",
                                                                "destination": "sftp-a"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=elsewhere.machine_app), base_url="http://m") as m:
        # a person, a token, a link with less than admin: never
        assert (await m.post(offsiterestore.API, json=body, headers=ADMIN)).status_code in (401, 403)
        dev = await m.post(offsiterestore.API, json=body, headers={
            **link_headers("central-developer-link-token-for-destinations", role="developer")})
        assert dev.status_code == 403
        # the admin link with facts that are not a copy's: refused, said why
        bad = await m.post(offsiterestore.API, json=body, headers=link_headers(CENTRAL_LINK_TOKEN))
        assert bad.status_code == 400 and "SHA-256" in bad.json()["error"]
    # the proxy refuses it with 404, as api/offsite
    assert (await elsewhere.post("/links/recv" + offsiterestore.API, headers=POST, json=body)).status_code == 404
    log = json.dumps(elsewhere.machine_app.state.access_log.recent())
    assert "refused" in log


async def test_a_backup_of_another_machine_or_not_kept_is_refused(elsewhere):
    # a copy whose facts are of another machine: never sent anywhere
    elsewhere.remote.put(elsewhere.found["sftp-a"], "f" * 32, file=FILE, content=elsewhere.backup,
                         facts_of={"file": FILE, "major": 20})
    resp = await elsewhere.get(plan_params(), headers=ADMIN)
    assert resp.status_code == 409 and "another machine" in resp.json()["error"]
    assert not any(p == offsiterestore.API for p, _ in elsewhere.machine.asked)
    # a developer of this panel, an unknown target: never
    assert (await elsewhere.get(plan_params(), headers={"Authorization": "Basic ZGV2OnNlY3JldA==",
                                                        "Accept": "application/json"})).status_code == 403
    assert (await elsewhere.get(plan_params(target="nowhere"), headers=ADMIN)).status_code == 404


async def test_the_rest_api_and_mcp_restore_too(elsewhere, restoring):
    made = await elsewhere.post("/api/access/tokens/save", headers=POST, json={"name": "boss", "role": "admin",
                                                                               "new": True})
    bearer = {"Authorization": f"Bearer {made.json()['token']}", "Accept": "application/json"}
    v1 = apiv1.PREFIX + "/links/lab4/copies/restore"
    plan = await elsewhere.post(v1, headers=bearer, json={"destination": "sftp-a", "server": "srv", "file": FILE})
    assert plan.status_code == 200, plan.text
    assert plan.json()["target"] == "recv" and plan.json()["plan"]["odoo"] == "20.0"
    mcp = await call(elsewhere, "restore_offsite_copy", headers={**MCP_HEADERS, **bearer}, link="lab4",
                     destination="sftp-a", server="srv", file=FILE, target="recv", workspace="acme", name="mcp",
                     allow_missing=True, dry_run=False)
    assert mcp.get("server") == "acme-mcp", mcp
    job = await job_of(elsewhere, mcp["job"])
    assert job["status"] == "success", job
    for text in (plan.text, json.dumps(mcp)):
        assert not any(s in text for s in elsewhere.secrets)


async def test_the_page_offers_the_server_field_on_a_machine_stopped(elsewhere):
    html = (await elsewhere.get("/backups", headers=ADMIN)).text
    assert 'id="fb-server"' in html and '"lab4"' in html.split("RESTORE_LINKS = ")[1].split(";")[0]
    data = (await elsewhere.get("/api/backups?link=lab4", headers=ADMIN)).json()
    assert data["stopped"] and any(r["file"] == FILE for r in data["rows"])


def test_the_facts_say_what_a_plan_needs(tmp_path):
    from omniacli import offsitefacts

    class Inst:
        server, role = "srv", "production"
    path = backup_zip(tmp_path / FILE)
    facts = offsitefacts.of_backup("a" * 32, Inst, "acme", path, hashlib.sha256(path.read_bytes()).hexdigest(),
                                   "automatic")
    assert facts["dump"] == "zip" and facts["unpacked"] > 0 and facts["extensions"] == [] and facts["major"] == 20
    info = offsiterestore.info_of(offsiterestore.checked_facts(json.loads(json.dumps(facts)), FILE))
    assert (info["kind"], info["major"], info["database"], info["size"]) == ("zip", 20, "Acme_Prod", facts["unpacked"])
    for bad in ({**facts, "sha256": "x"}, {**facts, "major": None}, {**facts, "file": "other.zip"}):
        with pytest.raises(offsiterestore.FactsError):
            offsiterestore.checked_facts(bad, FILE)
    assert tempfile and shutil and Path
