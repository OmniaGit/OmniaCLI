"""Flows (flows.py): recipes run in order as one job, with the sources
taken once and each block's input the build of this run."""

import pytest
import yaml

from omniacli import flows
from omniacli.config import ConfigError

from .conftest import sh
from .test_build_jobs import SAVE
from .test_vbox import auth, client, fake_vbox, wait_job  # noqa: F401 (fixtures)

API = {"url": "https://git.example.com/api.git", "branch": "2026", "dev_branches": ["dev_2026"]}


def test_a_flow_is_read_and_written_back():
    flow = flows.parse("mc", {"label": "MultyCapture", "blocks": {"unit": "mc-unit", "build": {"recipe": "mc"},
                                                                  "ui": "mc-ui", "other": "x"},
                              "links": ["unit -> build", ["build", "ui"], "unit->build"]})
    assert flow.links == [("unit", "build"), ("build", "ui")]
    assert flow.columns() == [["unit", "other"], ["build"], ["ui"]]
    assert flow.before("ui") == ["build"] and flow.after("unit") == ["build"]
    assert flows.parse("mc", flows.to_dict(flow)) == flow
    assert flows.problems(flow, {"mc", "mc-unit", "mc-ui"}) == ["block other: no recipe x"]


@pytest.mark.parametrize("data, error", [
    ({"blocks": {}}, "blocks is a mapping"),
    ({"blocks": {"a": "x"}, "links": ["a -> b"]}, "names no block b"),
    ({"blocks": {"a": "x"}, "links": ["a -> a"]}, "goes back to its own block"),
    ({"blocks": {"a": "x", "b": "y"}, "links": ["a -> b", "b -> a"]}, "make a loop"),
    ({"blocks": {"a": "x"}, "links": ["a"]}, "is not a line"),
    ({"blocks": {"a": "x"}, "steps": []}, "no key steps"),
])
def test_what_a_flow_refuses(data, error):
    with pytest.raises(ConfigError, match=error):
        flows.parse("f", data)


async def setup(client, fake_vbox, tmp_path, monkeypatch, unit_exit=0):
    from .test_buildsources import remotes
    base = remotes(tmp_path, monkeypatch)
    data = fake_vbox()
    data["vms"][0].update(guest_user="uomnia", root_password="s3cret", scripts={
        "C:\\Windows\\System32\\cmd.exe": {"output": "sources"},
        "C:\\tools\\unit.exe": {"output": "unit tests", "exit": unit_exit},
        "C:\\tools\\make.exe": {"output": "compiled", "creates_last_arg": True},
        "C:\\tools\\ui.exe": {"output": "ui tests", "creates_last_arg": True}})
    fake_vbox(vms=data["vms"])
    resp = await client.post(SAVE, headers=auth(), json={
        "name": "builder", "type": "vbox_windows", "values": {"vm": "debian13", "settle": 0},
        "guest_user": "uomnia", "guest_password": "s3cret"})
    assert resp.status_code == 200, resp.text
    publish = tmp_path / "published"
    client.settings.builds_file.write_text(yaml.safe_dump({
        "app": {"build_on": ["builder"], "repositories": {"api": API}, "product": "App", "publish": str(publish),
                "steps": [{"script": "C:\\tools\\make.exe", "args": ["{output}\\app.exe"]}], "results": "*.exe"},
        "app-unit": {"build_on": ["builder"], "type": "test", "repositories": {"api": API},
                     "steps": ["C:\\tools\\unit.exe"]},
        "app-ui": {"build_on": ["builder"], "type": "test", "inputs": {"app": "app"},
                   "repositories": {"tests": API},
                   "steps": [{"script": "C:\\tools\\ui.exe", "args": ["{output}\\junit.xml"]}],
                   "results": "*.xml"}}))
    resp = await client.post("/api/flows/save", headers=auth(), json={
        "name": "app-flow", "label": "app, tested", "blocks": {"unit": "app-unit", "build": "app", "ui": "app-ui"},
        "links": ["unit -> build", "build -> ui"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["columns"] == [["unit"], ["build"], ["ui"]] and resp.json()["problems"] == []
    return base


async def test_a_flow_runs_its_blocks_in_order_on_the_same_commits(client, fake_vbox, tmp_path, monkeypatch):
    base = await setup(client, fake_vbox, tmp_path, monkeypatch)
    dev = sh("git", "-C", str(base / "api.git"), "rev-parse", "dev_2026")
    data = await wait_job(client, (await client.post("/api/flows/app-flow/run", headers=auth(),
                                                     json={"kind": "develop"})).json()["job"])
    assert data["status"] == "success", "\n".join(data["lines"])
    assert data["title"] == "Flow app, tested (develop)"
    blocks = data["result"]["blocks"]
    assert [blocks[b]["status"] for b in ("unit", "build", "ui")] == ["success"] * 3
    version = blocks["build"]["version"]
    # the test after the build carries the version the build made in this run
    assert version and blocks["ui"]["version"] == version and blocks["unit"]["version"] == ""
    assert list(data["result"]["sources"].values()) == [{"commit": dev, "branch": "dev_2026",
                                                         "from": "the flow's sources"}]
    for block in ("unit", "build", "ui"):
        child = (await client.get(f"/api/jobs/{blocks[block]['job']}", headers=auth())).json()
        assert child["status"] == "success"
        assert child["source"] == "flow app-flow: manual: admin"
        assert all(s["commit"] == dev for s in child["result"]["sources"].values()), (block, child["result"])
    started = [line.split("--- ", 1)[1] for line in data["lines"] if " started (job " in line]
    assert [s.split(":")[0] for s in started] == ["unit", "build", "ui"]
    rows = (await client.get("/api/flows", headers=auth())).json()["flows"]
    assert rows[0]["last"]["status"] == "success" and rows[0]["columns"] == [["unit"], ["build"], ["ui"]]
    # the drawing: the flow's states of its last run, the run's own chart
    assert rows[0]["states"]["build"]["status"] == "success"
    assert data["result"]["chart"] == {"name": "app-flow", "columns": [["unit"], ["build"], ["ui"]],
                                       "blocks": {"unit": "app-unit", "build": "app", "ui": "app-ui"},
                                       "links": ["unit -> build", "build -> ui"]}
    assert "data-flow-chart" not in (await client.get("/jobs", headers=auth())).text
    page = (await client.get("/flows", headers=auth())).text
    assert "Flows" in page and "OmniaFlowChart.draw" in page and "data-flow-chart" in page
    # the flow's own page: its form, the editor with the recipes to pick from, its runs
    assert 'href="/flows/app-flow"' in page and 'href="/flows/new"' in page and "data-fe-add" not in page
    page = (await client.get("/flows/app-flow", headers=auth())).text
    assert 'data-fe-add="recipe"' in page and '<option value="app-unit">' in page
    assert f'/jobs/{data["id"]}' in page and '"name": "app-flow"' in page
    page = (await client.get("/flows/new", headers=auth())).text
    assert "New flow" in page and 'data-fe-add="recipe"' in page
    assert (await client.get("/flows/nothing", headers=auth())).status_code == 404
    # previous / next from a list: its items marked, the widget in every page
    assert 'data-nav="app, tested"' in (await client.get("/flows", headers=auth())).text
    page = (await client.get("/jobs", headers=auth())).text
    assert f'href="/jobs/{data["id"]}" data-nav>' in page and '"omniacli-item-nav"' in page
    page = (await client.get(f"/jobs/{data['id']}", headers=auth())).text
    assert 'id="flow-chart"' in page and "window.OmniaFlowChart = " in page
    child = (await client.get(f"/jobs/{blocks['unit']['job']}", headers=auth())).text
    assert 'id="flow-chart"' not in child


async def test_a_block_that_fails_stops_the_blocks_after_it(client, fake_vbox, tmp_path, monkeypatch):
    await setup(client, fake_vbox, tmp_path, monkeypatch, unit_exit=1)
    data = await wait_job(client, (await client.post("/api/flows/app-flow/run", headers=auth())).json()["job"])
    assert data["status"] == "failed"
    blocks = data["result"]["blocks"]
    assert [blocks[b]["status"] for b in ("unit", "build", "ui")] == ["failed", "skipped", "skipped"]
    assert data["error"].endswith("blocks that did not succeed: unit (failed)")
    assert any("build: skipped (unit failed, the line waits for success)" in line for line in data["lines"])
    resp = await client.post("/api/flows/app-flow/run", headers=auth(), json={"kind": "release"})
    assert resp.status_code == 400 and "runs in its own stage, develop" in resp.json()["error"]
    assert (await client.post("/api/flows/app-flow/delete", headers=auth())).json() == {"ok": True}
    assert (await client.get("/api/flows", headers=auth())).json()["flows"] == []


async def test_a_links_build_takes_the_commits_a_flow_chose(client):
    """A build recipe a link sent, run by a flow there: its version, its tag
    and the commits the flow took."""
    commit = "b" * 40
    client.settings.builds_file.write_text(yaml.safe_dump({
        "app": {"build_on": ["builder"], "kept_by": "office", "repositories": {"api": API}, "steps": ["C:\\t.bat"]}}))
    resp = await client.post("/api/builds/app/run", headers=auth(), json={
        "kind": "develop", "version": "2026.1.4", "tag": "dev_app_2026.1.4",
        "commits": {"api": {"commit": commit, "branch": "dev_2026", "from": "the flow's sources"}}})
    assert resp.status_code == 200, resp.text
    data = await wait_job(client, resp.json()["job"])
    # the machine is missing here: the commits were taken, not refused
    assert "commits" not in (data.get("error") or "")
    resp = await client.post("/api/builds/app/run", headers=auth(), json={
        "kind": "develop", "version": "2026.1.5", "commits": {"api": {"commit": commit}}, "tag": "dev_x_1"})
    assert resp.status_code == 400 and "is not the tag" in resp.json()["error"]


async def test_a_repository_block_merges_as_the_author_and_the_blocks_after_take_its_commit(
        client, fake_vbox, tmp_path, monkeypatch):
    base = await setup(client, fake_vbox, tmp_path, monkeypatch)
    from .test_buildsources import commit
    seed = base / "api_seed"
    sh("git", "checkout", "-q", "2026", cwd=seed)
    commit(seed, "other.txt", "fix on 2026\n", "a fix on 2026")
    sh("git", "push", "-q", "origin", "HEAD:2026", cwd=seed)
    before = sh("git", "-C", str(base / "api.git"), "rev-parse", "2026")
    flow = {"name": "release", "blocks": {
        "rel": {"repository": API["url"], "do": ["merge dev_2026 into 2026", "tag rel_1"]},
        "unit": "app-unit",
        "pub": {"repository": API["url"], "do": ["push 2026"]}}, "links": ["rel -> unit", "unit -> pub"]}
    resp = await client.post("/api/flows/save", headers=auth(), json=flow)
    assert resp.status_code == 400 and "admin has no email" in resp.json()["error"]
    client.settings.emails["admin"] = "admin@example.com"
    resp = await client.post("/api/flows/save", headers=auth(), json=flow)
    assert resp.status_code == 200, resp.text
    row = next(f for f in (await client.get("/api/flows", headers=auth())).json()["flows"] if f["name"] == "release")
    assert row["by"] == "admin" and row["blocks"]["rel"]["do"] == ["merge dev_2026 into 2026", "tag rel_1"]
    data = await wait_job(client, (await client.post("/api/flows/release/run", headers=auth())).json()["job"])
    assert data["status"] == "success", "\n".join(data["lines"])
    bare = str(base / "api.git")
    merged = data["result"]["blocks"]["rel"]["commit"]
    assert merged != before and data["result"]["blocks"]["pub"]["commit"] == merged
    # 2026 moved by the push after the tests, not by the merge
    assert sh("git", "-C", bare, "rev-parse", "2026") == merged
    assert any("merged here, 2026 not pushed" in line for line in data["lines"])
    assert sh("git", "-C", bare, "log", "-1", "--format=%an <%ae> %P", merged).startswith("admin <admin@example.com> ")
    assert len(sh("git", "-C", bare, "log", "-1", "--format=%P", merged).split()) == 2
    assert sh("git", "-C", bare, "rev-parse", "rel_1^{commit}") == merged
    child = (await client.get(f"/api/jobs/{data['result']['blocks']['unit']['job']}", headers=auth())).json()
    assert child["result"]["sources"]["api"]["commit"] == merged, child["result"]
    # a recipe of that repository not after the block: refused before anything is done
    flow["links"] = ["unit -> pub"]
    assert (await client.post("/api/flows/save", headers=auth(), json={**flow, "original": "release"})).status_code == 200
    data = await wait_job(client, (await client.post("/api/flows/release/run", headers=auth())).json()["job"])
    assert data["status"] == "failed" and "no line brings unit after it" in data["error"]


@pytest.mark.parametrize("do, error", [
    (["merge a into"], "is not an operation"),
    (["pull a"], "is not an operation"),
    (["take a..b"], "not a branch or tag name"),
])
def test_what_a_repository_block_refuses(do, error):
    with pytest.raises(ConfigError, match=error):
        flows.parse("f", {"blocks": {"r": {"repository": API["url"], "do": do}}})


async def test_a_script_block_runs_after_the_build_with_its_version(client, fake_vbox, tmp_path, monkeypatch):
    """A script recipe: no sources, its scripts tools of the OmniaCLI it
    runs on; in a flow it takes the build of the run, and tags nothing."""
    from omniacli import buildsources
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    data = yaml.safe_load(client.settings.builds_file.read_text())
    with pytest.raises(ConfigError, match="names no repository"):
        from omniacli.builds import parse_recipe
        parse_recipe({**data["app-ui"], "type": "script"}, "x")
    tools = buildsources.tools_dir(client.settings.builds_dir)
    tools.mkdir(parents=True, exist_ok=True)
    (tools / "notify.bat").write_text("@echo notify\r\n")
    data["app-notify"] = {"build_on": ["builder"], "type": "script", "inputs": {"app": "app"}, "tools": ["notify.bat"],
                          "steps": [{"script": "C:\\tools\\ui.exe", "args": ["{output}\\done.txt"]}], "results": "*.txt"}
    client.settings.builds_file.write_text(yaml.safe_dump(data))
    resp = await client.post("/api/flows/save", headers=auth(), json={
        "name": "notify", "blocks": {"build": "app", "notify": "app-notify"}, "links": ["build -> notify"]})
    assert resp.status_code == 200, resp.text
    run = await wait_job(client, (await client.post("/api/flows/notify/run", headers=auth())).json()["job"])
    assert run["status"] == "success", "\n".join(run["lines"])
    blocks = run["result"]["blocks"]
    assert blocks["notify"]["version"] == blocks["build"]["version"] != ""
    child = (await client.get(f"/api/jobs/{blocks['notify']['job']}", headers=auth())).json()
    assert child["title"].startswith("Script ") and child["result"]["type"] == "script"
    assert not child["result"].get("tagged")


async def test_tests_that_fail_keep_the_branch_where_it_was(client, fake_vbox, tmp_path, monkeypatch):
    """merge, tests, push: the tests fail, the push is skipped, the branch
    on the remote stays where it was."""
    base = await setup(client, fake_vbox, tmp_path, monkeypatch, unit_exit=1)
    from .test_buildsources import commit
    seed = base / "api_seed"
    sh("git", "checkout", "-q", "2026", cwd=seed)
    commit(seed, "other.txt", "fix on 2026\n", "a fix on 2026")
    sh("git", "push", "-q", "origin", "HEAD:2026", cwd=seed)
    before = sh("git", "-C", str(base / "api.git"), "rev-parse", "2026")
    client.settings.emails["admin"] = "admin@example.com"
    resp = await client.post("/api/flows/save", headers=auth(), json={"name": "release", "blocks": {
        "rel": {"repository": API["url"], "do": ["merge dev_2026 into 2026"]}, "unit": "app-unit",
        "pub": {"repository": API["url"], "do": ["push 2026"]}}, "links": ["rel -> unit", "unit -> pub"]})
    assert resp.status_code == 200, resp.text
    data = await wait_job(client, (await client.post("/api/flows/release/run", headers=auth())).json()["job"])
    blocks = data["result"]["blocks"]
    assert [blocks[b]["status"] for b in ("rel", "unit", "pub")] == ["success", "failed", "skipped"]
    assert sh("git", "-C", str(base / "api.git"), "rev-parse", "2026") == before


async def test_a_flow_runs_in_its_own_stage(client, fake_vbox, tmp_path, monkeypatch):
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    resp = await client.post("/api/flows/save", headers=auth(), json={
        "name": "t", "stage": "test", "blocks": {"unit": "app-unit"}})
    assert resp.status_code == 200, resp.text
    row = next(f for f in (await client.get("/api/flows", headers=auth())).json()["flows"] if f["name"] == "t")
    assert row["stage"] == "test"
    resp = await client.post("/api/flows/t/run", headers=auth(), json={"kind": "develop"})
    assert resp.status_code == 400 and "its own stage, test" in resp.json()["error"]
    data = await wait_job(client, (await client.post("/api/flows/t/run", headers=auth())).json()["job"])
    assert data["title"].endswith("(test)") and data["result"]["kind"] == "test"
    assert (await client.post("/api/flows/save", headers=auth(), json={
        "name": "u", "stage": "release", "blocks": {"unit": "app-unit"}})).status_code == 400


def test_conditions_and_checks_are_read_and_written_back():
    flow = flows.parse("f", {"blocks": {"t": "tests", "g": {"check": "t", "junit": "passed >= 95%"}, "p": "push",
                                        "w": "warn", "c": "clean"},
                             "links": ["t -> g", "g -> p", "g -> w if failed", "t -> c always"]})
    assert flow.condition("g", "w") == "failed" and flow.condition("t", "c") == "always"
    assert flow.condition("g", "p") == "success"
    assert flows.parse("f", flows.to_dict(flow)) == flow
    assert flows.to_dict(flow)["blocks"]["g"] == {"check": "t", "junit": "passed >= 95%"}
    with pytest.raises(ConfigError, match="must be a recipe block before it"):
        flows.parse("f", {"blocks": {"t": "tests", "g": {"check": "t", "junit": "failures <= 0"}}})
    with pytest.raises(ConfigError, match="share"):
        flows.parse("f", {"blocks": {"t": "x", "g": {"check": "t", "junit": "failures <= 5%"}}, "links": ["t -> g"]})


def test_a_check_counts_the_junit_files(tmp_path):
    (tmp_path / "a.xml").write_text('<testsuites><testsuite tests="10" failures="1" errors="0" skipped="2"/>'
                                    '<testsuite tests="5" failures="0" errors="1" skipped="0"/></testsuites>')
    (tmp_path / "b.xml").write_text('<testsuite tests="5" failures="0" errors="0" skipped="0"/>')
    (tmp_path / "c.xml").write_text("<other/>")
    counts = flows.junit_counts([tmp_path / n for n in ("a.xml", "b.xml", "c.xml", "gone.xml")])
    assert counts == {"tests": 20, "failures": 1, "errors": 1, "skipped": 2, "files": 2}
    check = flows.parse("f", {"blocks": {"t": "x", "g": {"check": "t", "junit": "passed >= 90%"}},
                              "links": ["t -> g"]}).blocks["g"]
    holds, read = flows.check_holds(check, counts)
    # 16 passed of 18 run: 88.9%
    assert not holds and "88.9% passed" in read
    check.value = 88
    assert flows.check_holds(check, counts)[0]


@pytest.mark.parametrize("junit, unit_exit, expected", [
    ("failures <= 0", 0, {"check": "success", "build": "success", "warn": "skipped"}),
    ("failures <= 0", 1, {"check": "skipped", "build": "skipped", "warn": "skipped"}),
    ("passed >= 11", 0, {"check": "failed", "build": "skipped", "warn": "success"}),
])
async def test_a_check_decides_which_blocks_go_on(client, fake_vbox, tmp_path, monkeypatch, junit, unit_exit,
                                                   expected):
    """tests -> check -> build, check -> warn if failed: the junit file of
    the tests decides."""
    await setup(client, fake_vbox, tmp_path, monkeypatch, unit_exit=unit_exit)
    data = yaml.safe_load(client.settings.builds_file.read_text())
    data["app-unit"]["steps"] = [{"script": "C:\\tools\\unit.exe", "args": ["{output}\\junit.xml"]}]
    data["app-unit"]["results"] = "*.xml"
    data["app-warn"] = {"build_on": ["builder"], "type": "script", "steps": ["C:\\tools\\ui.exe"]}
    client.settings.builds_file.write_text(yaml.safe_dump(data))
    vms = fake_vbox()["vms"]
    vms[0]["scripts"]["C:\\tools\\unit.exe"] = {
        "output": "unit tests", "exit": unit_exit, "creates_last_arg": True,
        "content": '<testsuite tests="10" failures="0" errors="0" skipped="0"/>'}
    fake_vbox(vms=vms)
    resp = await client.post("/api/flows/save", headers=auth(), json={
        "name": "gated", "blocks": {"unit": "app-unit", "check": {"check": "unit", "junit": junit},
                                    "build": "app", "warn": "app-warn"},
        "links": ["unit -> check", "check -> build", "check -> warn if failed"]})
    assert resp.status_code == 200, resp.text
    run = await wait_job(client, (await client.post("/api/flows/gated/run", headers=auth())).json()["job"])
    blocks = run["result"]["blocks"]
    assert {b: blocks[b]["status"] for b in expected} == expected, "\n".join(run["lines"])
    failed = unit_exit or expected["check"] == "failed"
    assert run["status"] == ("failed" if failed else "success")
    if expected["check"] != "skipped":
        assert "10 tests in 1 junit file(s): 10 passed" in blocks["check"]["read"]


async def ask_and_wait(client, flow_job: str, block: str):
    import asyncio
    for _ in range(400):
        data = (await client.get(f"/api/jobs/{flow_job}", headers=auth())).json()
        if (data.get("result") or {}).get("blocks", {}).get(block, {}).get("asking"):
            return data
        await asyncio.sleep(0.05)
    raise AssertionError(f"{block} never asked")


@pytest.mark.parametrize("approve", [True, False])
async def test_an_approval_block_waits_for_an_admin(client, fake_vbox, tmp_path, monkeypatch, approve):
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    resp = await client.post("/api/flows/save", headers=auth(), json={
        "name": "asked", "blocks": {"unit": "app-unit", "ok": {"approve": "Build it?", "within": "1h"}, "build": "app"},
        "links": ["unit -> ok", "ok -> build"]})
    assert resp.status_code == 200, resp.text
    assert flows.parse("asked", {"blocks": {"ok": {"approve": "Build it?", "within": "1h"}}}).blocks["ok"].seconds == 3600
    job = (await client.post("/api/flows/asked/run", headers=auth())).json()["job"]
    data = await ask_and_wait(client, job, "ok")
    assert data["result"]["blocks"]["ok"]["approve"] == "Build it?" and data["result"]["blocks"]["build"]["status"] == "waiting"
    rows = (await client.get("/api/flows", headers=auth())).json()["flows"]
    assert next(r for r in rows if r["name"] == "asked")["asking"] == ["ok"]
    resp = await client.post(f"/api/flows/runs/{job}/ok/answer", headers=auth(), json={"approve": approve})
    assert resp.status_code == 200, resp.text
    data = await wait_job(client, job)
    blocks = data["result"]["blocks"]
    assert blocks["ok"]["by"] == "admin" and "asking" not in blocks["ok"]
    if approve:
        assert data["status"] == "success" and blocks["build"]["status"] == "success"
    else:
        assert data["status"] == "failed" and blocks["build"]["status"] == "skipped"
        assert blocks["ok"]["error"] == "refused by admin"
    resp = await client.post(f"/api/flows/runs/{job}/ok/answer", headers=auth(), json={"approve": True})
    assert resp.status_code == 404


async def test_an_approval_nobody_gives_fails_in_time(client, fake_vbox, tmp_path, monkeypatch):
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    monkeypatch.setitem(flows.WITHIN_SECONDS, "m", 0.3)
    await client.post("/api/flows/save", headers=auth(), json={
        "name": "late", "blocks": {"ok": {"approve": "Go?", "within": "1m"}, "warn": "app-unit"},
        "links": ["ok -> warn if failed"]})
    data = await wait_job(client, (await client.post("/api/flows/late/run", headers=auth())).json()["job"])
    blocks = data["result"]["blocks"]
    assert blocks["ok"]["status"] == "failed" and blocks["ok"]["error"] == "nobody answered within 1m"
    assert blocks["warn"]["status"] == "success"


@pytest.mark.parametrize("data, error", [
    ({"approve": ""}, "approve is the question"),
    ({"approve": "Go?", "within": "40d"}, "at most 30d"),
    ({"approve": "Go?", "within": "soon"}, "at most 30d"),
])
def test_what_an_approval_block_refuses(data, error):
    with pytest.raises(ConfigError, match=error):
        flows.parse("f", {"blocks": {"ok": data}})
