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
import os
import sys

import httpx
import pytest

pytest.importorskip("mcp")  # the restore code is MCP's restore_new_instance

from omniacli import (apiv1, destinations, jobs as jobs_mod, offsite, offsitefacts, offsiterestore,  # noqa: E402
                      offsitestopped, ops, pullcrypto, stacktemplates, workspaceops)
from omniacli.config import LinkTarget, Workspace  # noqa: E402
from omniacli.jobs import JobFailed  # noqa: E402

from .test_mcp import HEADERS as MCP_HEADERS, call  # noqa: E402
from .test_mcp_restore import OPENERP, TEMPLATE, backup_zip, openerp_zip, restoring  # noqa: E402,F401
from .test_offsite_central import ADMIN, CENTRAL_LINK_TOKEN, POST, link_headers, pair  # noqa: E402,F401
from .test_offsite_stopped import stopped  # noqa: E402,F401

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

    pair.bodies = []
    pair.slow_older = False

    async def routed(request):
        pair.machine.asked.append((request.url.path, dict(request.headers)))
        if request.url.path == offsiterestore.API:
            pair.bodies.append(json.loads(request.content))
        if pair.slow_older and request.url.path == "/api/backups" and request.url.host == "machine.test":
            # an older OmniaCLI that answers its list late: 404 after the listing of the copies started
            await asyncio.sleep(2.5)
            return httpx.Response(404, json={"detail": "Not Found"})
        if request.url.host in pair.down:
            raise httpx.ConnectError("Connection refused")
        return await asgi.handle_async_request(request)
    monkeypatch.setattr(pair.machine, "handle_async_request", routed)
    pair.fetched = []
    pair.hold = None

    async def fetch(dest, folder, name, local_dir):
        pair.fetched.append({"dest": dest, "folder": folder, "name": name, "local_dir": local_dir})
        if pair.hold is not None:
            await pair.hold.wait()
        source = pair.remote.file(dest, folder, name)
        if not source.is_file():
            raise JobFailed(f"{name}: not found in {dest.name}")
        local_dir.mkdir(parents=True, exist_ok=True)
        target = local_dir / name[:-len(destinations.SUFFIX)]
        pullcrypto.decrypt_file(pullcrypto.parse_key(dest.key), destinations.CONTEXT, source, target)
        return target
    pair.bring = offsiterestore.bring
    monkeypatch.setattr(offsiterestore, "bring", fetch)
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


def test_the_facts_of_an_openerp_61_backup_say_its_series(tmp_path):
    """07/12/2026: a copy of an OpenERP 6.1 backup was refused «its facts say no Odoo version» (major 6, the facts
    took 8 and more). Its series is read from its facts' version: 6.1 stays 6.1, 6.0 stays 6.0 (never loaded into a
    6.1 instance); a 6 that says no second number is no series."""
    class Inst:
        server, role = "srv", "production"
    for series in ("6.1", "6.0"):
        (tmp_path / series).mkdir()
        path = openerp_zip(tmp_path / series / FILE, series)
        facts = offsitefacts.of_backup("a" * 32, Inst, "acme", path, hashlib.sha256(path.read_bytes()).hexdigest(),
                                       "automatic")
        assert facts["major"] == 6
        info = offsiterestore.info_of(offsiterestore.checked_facts(json.loads(json.dumps(facts)), FILE))
        assert (info["major"], info["series"]) == (6, series) and facts["series"] == series
        # (review) the dump's own series, as dumpinfo.read says it, even when its version says one number only
        info = offsiterestore.info_of(offsiterestore.checked_facts({**facts, "odoo": "6"}, FILE))
        assert info["series"] == series
    # a copy made before the facts said the series: from their version, both numbers or none
    old = {k: v for k, v in facts.items() if k != "series"}
    assert offsiterestore.info_of(offsiterestore.checked_facts(old, FILE))["series"] == "6.0"
    for odoo in ("6", "7.0", None):
        with pytest.raises(offsiterestore.FactsError, match="say Odoo 6 and no series of it"):
            offsiterestore.checked_facts({**old, "odoo": odoo}, FILE)
    with pytest.raises(offsiterestore.FactsError, match="say Odoo 6 and no series of it"):
        offsiterestore.checked_facts({**old, "series": "7.0", "odoo": None}, FILE)
    assert offsiterestore.info_of(offsiterestore.checked_facts({**facts, "major": 20, "odoo": None}, FILE))["series"] \
        == "20.0"


async def test_a_copy_of_an_openerp_61_backup_plans_from_openerp_61(elsewhere, monkeypatch, tmp_path):
    found = {t.name: t for t in (stacktemplates.load_template(TEMPLATE), stacktemplates.load_template(OPENERP))}
    monkeypatch.setattr(workspaceops, "templates", lambda: found)
    for series, said in (("6.1", None), ("6.0", "this machine has no template of Odoo 6.0")):
        body = openerp_zip(tmp_path / f"{series}.zip", series).read_bytes()
        elsewhere.remote.put(elsewhere.found["sftp-a"], elsewhere.machine_id, file=FILE, content=body, facts_of={
            "file": FILE, "odoo": f"{series}.1.3", "major": 6, "database": "atra", "filestore": False, "dump": "zip",
            "unpacked": 4096, "extensions": [], "modules": ["base", "web"]})
        resp = await elsewhere.get(plan_params(), headers=ADMIN)
        text = json.dumps(resp.json())
        if said is None:
            assert resp.status_code == 200, resp.text
            plan = resp.json()["plan"]
            assert plan["odoo"] == "6.1" and plan["new_instance"]["template"] == "openerp-6.1", plan
        else:
            assert said in text and "openerp-6.1" not in text, text


# --- the review of 1c2e961 -------------------------------------------------------------------------------------------

FAKE_RCLONE = """#!{python}
import os, shutil, sys
args = sys.argv[1:]
if args[0] == "obscure":
    print("obscured")
    sys.exit(0)
# rclone -v says where it is: the remote's folder, the host, the user
sys.stderr.write("INFO  : sftp://omnia@172.30.0.9:22/vault/sftp-a: connected as omnia to 172.30.0.9\\n")
src = [a for a in args if a.startswith("omniacli:")][0]
if os.environ.get("FAKE_FAIL"):
    sys.stderr.write("ERROR : " + src + ": couldn't connect SSH: dial tcp 172.30.0.9:22: connection refused\\n")
    sys.exit(1)
shutil.copyfile(os.path.join(os.environ["FAKE_ROOT"], src.split(":", 1)[1]), args[-1])
"""


@pytest.fixture
def fake_rclone(elsewhere, tmp_path, monkeypatch):
    """The real bring with a fake rclone that reads the remote of the tests and says where it is."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    (bindir / "rclone").write_text(FAKE_RCLONE.format(python=sys.executable))
    (bindir / "rclone").chmod(0o755)
    path = f"{bindir}:{os.environ.get('PATH', '')}"
    monkeypatch.setenv("PATH", path)
    monkeypatch.setattr(ops, "_ENV", {**ops._ENV, "PATH": path, "FAKE_ROOT": str(elsewhere.remote.root)})
    monkeypatch.setattr(offsiterestore, "bring", elsewhere.bring)
    return monkeypatch


async def test_the_job_never_says_where_the_destination_is(elsewhere, fake_rclone, restoring):
    words = ("vault/sftp-a", "172.30.0.9", "omnia@", "omniacli:")
    create = {"link": "lab4", "destination": "sftp-a", "server": "srv", "file": FILE, "target": "recv",
              "workspace": "acme", "allow_missing": True}
    made = await elsewhere.post("/api/offsite-restore", headers=POST, json={**create, "name": "said"})
    job = await job_of(elsewhere, made.json()["job"])
    assert job["status"] == "success", job
    assert any(f"{FILE} is here, decrypted" in line for line in job["lines"])
    # rclone failing: its error names the destination, never where it is
    fake_rclone.setattr(ops, "_ENV", {**ops._ENV, "FAKE_FAIL": "1"})
    failed = await elsewhere.post("/api/offsite-restore", headers=POST, json={**create, "name": "cut"})
    job2 = await job_of(elsewhere, failed.json()["job"])
    assert job2["status"] == "failed" and "connection refused" in job2["error"] and "sftp-a" in job2["error"]
    for found in (job, job2):
        text = "\n".join(found["lines"]) + str(found["error"])
        assert not [w for w in words if w in text], text
    # the jobs' files on the disk of the machine too
    saved = "".join(p.read_text() for p in elsewhere.m.jobs_dir.glob("*.json"))
    assert not [w for w in words if w in saved]


async def test_a_creation_without_a_machine_reads_nothing(elsewhere, monkeypatch):
    read = []
    cat = offsitestopped.cat

    async def counted(dest, folder, name):
        read.append(name)
        async for piece in cat(dest, folder, name):
            yield piece
    monkeypatch.setattr(offsitestopped, "cat", counted)
    resp = await elsewhere.post("/api/offsite-restore", headers=POST, json={
        "link": "lab4", "destination": "sftp-a", "server": "srv", "file": FILE})
    assert resp.status_code == 400 and "target" in resp.json()["error"]
    assert read == []


async def test_a_listing_that_fails_names_no_place(monkeypatch):
    dest = destinations.parse_destination("sftp-a", {
        "kind": "sftp", "path": "kept", "settings": {"host": "10.9.8.7", "user": "omniauser",
                                                     "pass": "Never-Said-pw-1"}, "key": pullcrypto.new_key()})

    async def failing(d):
        raise JobFailed("rclone lsjson on sftp-a: omniauser@10.9.8.7: directory kept/srv not found")
    monkeypatch.setattr(offsite, "list_all", failing)
    listed = await offsitestopped._listed(dest, 5)
    assert listed.error and not [w for w in ("omniauser", "10.9.8.7", "kept") if w in listed.error], listed.error


async def test_a_restart_before_the_job_runs_frees_the_name_too(elsewhere, restoring):
    # the job waits for its instance: nothing of it ran, its file says already why a restart fails it
    lock = elsewhere.machine_app.state.jobs.lock("acme-wait/production")
    await lock.acquire()
    try:
        resp = await elsewhere.post("/api/offsite-restore", headers=POST, json={
            "link": "lab4", "destination": "sftp-a", "server": "srv", "file": FILE, "target": "recv",
            "workspace": "acme", "name": "wait", "allow_missing": True})
        job_id = resp.json()["job"]
        again = jobs_mod.JobManager(elsewhere.m.jobs_dir).get(job_id)
        assert again.status == "failed" and again.result.get("reserved") == "acme-wait"
    finally:
        lock.release()
    await job_of(elsewhere, job_id)


async def test_a_restart_after_the_instance_was_made_says_to_delete_it(elsewhere):
    job = jobs_mod.Job(id="20261130-230000-abcdef", title="Create srv from x.zip", instances=["srv/production"],
                       source="manual: link central (admin)", status="failed", error=offsiterestore.IF_INTERRUPTED,
                       result={"reserved": "srv"})
    elsewhere.machine_app.state.jobs.jobs[job.id] = job
    assert await elsewhere.machine_app.state.offsite_restore_freed() == []
    assert "srv was made before the restart" in job.error and "delete it" in job.error
    assert "srv" in elsewhere.m.workspaces["acme"].servers and "reserved" not in job.result


async def test_an_older_machine_stops_the_listing_and_says_its_use(elsewhere):
    elsewhere.down.clear()
    elsewhere.slow_older = True
    data = (await elsewhere.get("/api/backups?link=lab4", headers=ADMIN)).json()
    assert data["older"] and "rows" not in data
    log = json.dumps(elsewhere.app.state.access_log.recent())
    assert "started after 2 s without its list and stopped: lab4 answers" in log


async def test_the_machines_asked_get_no_id_nor_workspace_of_the_copy(elsewhere):
    assert (await elsewhere.get(plan_params(), headers=ADMIN)).status_code == 200
    assert elsewhere.bodies
    for body in elsewhere.bodies:
        assert "machine" not in body["facts"] and "workspace" not in body["facts"]
        assert body["facts"]["database"] == "Acme_Prod" and body["facts"]["sha256"]
