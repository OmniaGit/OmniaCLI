"""Recipes that test or install (builds.RECIPE_TYPES): no number of their
own but the version of the build they take, its commits, no merge, no
push, no tag."""

import pytest
import yaml

from omniacli import buildhistory, builds
from omniacli.config import ConfigError

from .conftest import sh
from .test_build_jobs import SAVE
from .test_vbox import auth, client, fake_vbox, wait_job  # noqa: F401 (fixtures)

API = {"url": "https://git.example.com/api.git", "branch": "2026", "dev_branches": ["dev_2026"]}


def parse(**data):
    return builds.parse_build("t", {"build_on": ["builder"], "steps": ["C:\\t.bat"], **data})


def test_a_test_or_install_recipe_is_read_and_written_back():
    build = parse(type="test", repositories={"api": API}, inputs={"tray": "api-tray"})
    assert build.recipe.type == "test" and build.recipe.tested_input() == "tray"
    data = builds.to_dict(build)
    assert data["type"] == "test" and "first_number" not in data
    assert builds.parse_build("t", data) == build
    # an install needs no repository; with two inputs, version_of says which one it carries
    build = parse(type="install", inputs={"tray": "api-tray", "bridge": "pycombridge"}, version_of="tray")
    assert build.recipe.repositories == [] and build.recipe.tested_input() == "tray"
    assert builds.parse_build("t", builds.to_dict(build)) == build
    assert "type" in builds.linked_recipe(build, "builder")
    # a build is still the default, and still needs repositories
    assert builds.to_dict(parse(repositories={"api": API})).get("type") is None
    with pytest.raises(ConfigError, match="needs repositories"):
        parse(type="build")
    # a test of the sources alone carries no version
    assert parse(type="test", repositories={"api": API}).recipe.tested_input() == ""


@pytest.mark.parametrize("data, error", [
    ({"type": "deploy"}, "type is build, test, install, script"),
    ({"type": "test", "product": "Tray", "publish": "/p"}, "product only for a build recipe"),
    ({"type": "test", "first_number": 7}, "first_number only for a build recipe"),
    ({"type": "install", "upload": {"develop": "site:x"}}, "upload only for a build recipe"),
    ({"type": "test", "inputs": {"a": "x", "b": "y"}}, "version_of names the one"),
    ({"type": "test", "inputs": {"a": "x"}, "version_of": "b"}, "not one of its inputs"),
    ({"repositories": {"api": API}, "inputs": {"a": "x"}, "version_of": "a"}, "version_of is for a test"),
    ({"type": "test", "install_on": ["tester"], "install": {"in_machine": "/p"}}, "install_on is for a build"),
])
def test_what_a_test_or_install_recipe_refuses(data, error):
    with pytest.raises(ConfigError, match=error):
        parse(**data)


def test_a_test_or_install_numbers_nothing(tmp_path):
    """Its line carries the version given, as often as it runs; a build's
    numbers never count it."""
    year = __import__("datetime").date.today().year
    assert buildhistory.start(tmp_path, "t", "j1", "develop", f"{year}.1.5", recipe_type="test") == f"{year}.1.5"
    assert buildhistory.start(tmp_path, "t", "j2", "develop", f"{year}.1.5", recipe_type="test") == f"{year}.1.5"
    assert buildhistory.start(tmp_path, "t", "j3", "develop", None, recipe_type="test") == ""
    buildhistory.finish(tmp_path, "t", f"{year}.1.5", "success", {"machine": "m"}, job="j1")
    buildhistory.finish(tmp_path, "t", f"{year}.1.5", "failed", {}, "broken", job="j2")
    entries = buildhistory.load(tmp_path, "t")
    assert [(e["job"], e["status"], e["type"]) for e in entries] == [
        ("j1", "success", "test"), ("j2", "failed", "test"), ("j3", "running", "test")]
    assert buildhistory.next_version(entries, year) == f"{year}.1.1"


async def test_a_test_recipe_runs_on_the_commits_of_the_build_it_tests(client, fake_vbox, tmp_path, monkeypatch):
    from .test_buildsources import remotes
    base = remotes(tmp_path, monkeypatch)
    bare = base / "api.git"
    stable = sh("git", "-C", str(bare), "rev-parse", "2026")
    data = fake_vbox()
    data["vms"][0].update(guest_user="uomnia", root_password="s3cret", scripts={
        "C:\\Windows\\System32\\cmd.exe": {"output": "sources"},
        "C:\\tools\\test.exe": {"output": "3 passed", "creates_last_arg": True}})
    fake_vbox(vms=data["vms"])
    resp = await client.post(SAVE, headers=auth(), json={
        "name": "builder", "type": "vbox_windows", "values": {"vm": "debian13", "settle": 0},
        "guest_user": "uomnia", "guest_password": "s3cret"})
    assert resp.status_code == 200, resp.text
    # the build it tests: a develop build of api-tray, made from 2026 (not
    # the newer dev_2026 a develop build of the test would take on its own)
    builds_dir = client.settings.builds_dir
    publish = tmp_path / "published"
    publish.mkdir()
    (publish / "dev_Tray.exe").write_text("tray\n")
    version = buildhistory.start(builds_dir, "api-tray", "job", "develop")
    buildhistory.finish(builds_dir, "api-tray", version, "success",
                        {"published": [str(publish / "dev_Tray.exe")],
                         "sources": {"api": {"branch": "2026", "commit": stable}}},
                        files=[publish / "dev_Tray.exe"])
    step = {"script": "C:\\tools\\test.exe", "args": ["{inputs}\\tray\\dev_Tray.exe", "{output}\\report.xml"]}
    client.settings.builds_file.write_text(yaml.safe_dump({
        "api-tray": {"build_on": ["builder"], "repositories": {"api": API}, "steps": ["C:\\x.bat"]},
        "api-test": {"build_on": ["builder"], "type": "test", "inputs": {"tray": "api-tray"},
                     "repositories": {"tests": {**API, "url": "https://git.example.com/api.git/"}},
                     "steps": [step], "results": "*.xml"},
        "api-unit": {"build_on": ["builder"], "type": "test", "repositories": {"api": API},
                     "steps": [step | {"args": ["{output}\\report.xml"]}]}}))

    for _ in range(2):
        data = await wait_job(client, (await client.post("/api/builds/api-test/run", headers=auth(),
                                                         json={"kind": "develop"})).json()["job"])
        assert data["status"] == "success", "\n".join(data["lines"])
    assert data["title"] == "Test api-test (develop)"
    result = data["result"]
    assert result["version"] == version and result["type"] == "test" and "tagged" not in result
    assert result["sources"]["tests"]["commit"] == stable and result["sources"]["tests"]["from"] == f"api-tray {version}"
    assert result["results"] == ["report.xml"]
    assert any(f"--- test of version {version} (OMNIA_BUILD_VERSION)" in line for line in data["lines"])
    vm = fake_vbox()["vms"][0]
    assert vm["envs"][-1] == ["C:\\tools\\test.exe", f"OMNIA_BUILD_VERSION={version}"]
    assert sh("git", "-C", str(bare), "tag") == ""
    history = (await client.get("/api/builds/api-test/history", headers=auth())).json()["builds"]
    assert [(h["version"], h["type"], h["status"]) for h in history] == [(version, "test", "success")] * 2

    # a test of the sources alone: no version, the stage's branch as it is
    heads = sh("git", "-C", str(bare), "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    for kind, branch in (("develop", "dev_2026"), ("test", "2026"), ("production", "2026")):
        data = await wait_job(client, (await client.post("/api/builds/api-unit/run", headers=auth(),
                                                         json={"kind": kind})).json()["job"])
        assert data["status"] == "success", "\n".join(data["lines"])
        assert data["result"]["version"] == "" and data["result"]["sources"]["api"]["branch"] == branch
        assert "merged" not in data["result"]["sources"]["api"]
        assert any("--- test of the sources (no build taken: no version)" in line for line in data["lines"])
    # nothing merged, made or pushed: no 2026_candidate, no tag
    assert sh("git", "-C", str(bare), "for-each-ref", "--format=%(refname:short) %(objectname)",
              "refs/heads") == heads
    assert sh("git", "-C", str(bare), "tag") == ""
    # a version is never given to a test of its own
    resp = await client.post("/api/builds/api-unit/run", headers=auth(), json={"version": version})
    assert resp.status_code == 400 and "carries the version of the build it takes" in resp.json()["error"]


async def test_a_links_test_recipe_takes_the_version_and_commits_it_is_given(client):
    """A test recipe a link sent: run with the version of the build there
    (or none) and the commits it chose; never with a tag."""
    commit = "a" * 40
    client.settings.builds_file.write_text(yaml.safe_dump({
        "api-test": {"build_on": ["builder"], "type": "test", "kept_by": "office",
                     "repositories": {"api": API}, "steps": ["C:\\t.bat"]}}))
    run = "/api/builds/api-test/run"
    for body in ({"kind": "develop", "version": "2026.1.4", "commits": {"api": {"commit": commit, "from": "x"}}},
                 {"kind": "develop", "version": ""}):
        resp = await client.post(run, headers=auth(), json=body)
        assert resp.status_code == 200, resp.text
        await wait_job(client, resp.json()["job"])
    for body, error in (
            ({"kind": "develop", "version": "2026.1.4", "tag": "dev_api-test_2026.1.4"}, "is not the tag"),
            ({"kind": "develop", "version": "2026.1.4", "commits": {"other": {"commit": commit}}}, "commits are"),
            ({"kind": "develop", "version": "2026.1.4", "commits": {"api": {"commit": "main"}}}, "commits are"),
            ({"kind": "develop"}, "which numbers its builds")):
        resp = await client.post(run, headers=auth(), json=body)
        assert resp.status_code == 400 and error in resp.json()["error"], (body, resp.text)
