# Copyright (C) 2026 OmniaSolutions S.n.c di Boscolo Matteo & C
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Recipe as an object (recipeops.py, objects/recipe): one recipe, the
stage chosen at the run."""
import copy

import pytest

from omniacli import buildhistory, buildinputs, builds, recipeops, recipetimes
from omniacli import flows as recipe_flows
from omniacli.config import ConfigError
from omniacli.objects.recipe import RecipeType

from .conftest import sh
from .test_build_jobs import SAVE
from .test_object_balancer import ask, done, head, save
from .test_vbox import auth, client, fake_vbox, wait_job  # noqa: F401 (fixtures)

DATA = {
    "product": "App",
    "sources": [{"repository": "api", "line": "2026"}],
    "machines": [{"machine": "builder"}],
    "blocks": [
        {"name": "merge", "kind": "merge", "stages": "test, production"},
        {"name": "tests", "kind": "run", "after": "merge", "files": "*.xml"},
        {"name": "passed", "kind": "check", "after": "tests always", "detail": "tests failures <= 0"},
        {"name": "build", "kind": "run", "after": "passed", "files": "*.exe"},
        {"name": "push", "kind": "push", "after": "build"},
        {"name": "tag", "kind": "tag", "after": "push"},
        {"name": "copy", "kind": "copy", "after": "tag", "files": "*.exe", "detail": "{space:published}"}],
    "steps": [
        {"block": "tests", "script": "{machine:unit}", "args": "\"{output}\\junit.xml\""},
        {"block": "build", "label": "Compile", "script": "{machine:make}",
         "args": "/src \"{repo:api}\" {output}\\app.exe"}],
}
VARIABLES = "unit=C:\\tools\\unit.exe\nmake=C:\\tools\\make.exe"
LINE = {"name": "2026", "production": "2026", "test": "2026_candidate", "develop": "dev_2026"}


def data(**more):
    return {**copy.deepcopy(DATA), **more}


def row(given, table, which, /, **more):
    next(r for r in given[table] if r.get("name", r.get("block")) == which).update(more)
    return given


def test_a_recipe_is_read_and_written_back():
    kind = RecipeType()
    recipe = kind.parse("app", data(env="A={sources}\\api\nB=x=y", first_number="7"))
    assert recipe.graph.columns() == [["merge"], ["tests"], ["passed"], ["build"], ["push"], ["tag"], ["copy"]]
    assert recipe.graph.condition("tests", "passed") == "always"
    assert recipe.sources[0].folder == "api" and recipe.env == {"A": "{sources}\\api", "B": "x=y"}
    again = kind.parse("app", kind.to_dict(recipe))
    assert again == recipe and again.fingerprint == recipe.fingerprint
    assert kind.parse("app", data()).fingerprint != recipe.fingerprint
    assert ("repository", "api") in kind.uses(recipe) and ("machine", "builder") in kind.uses(recipe)
    assert kind.uses(kind.follow(recipe, "machine", "builder", "other"))[1] == ("machine", "other")
    given = row(data(machines=[{"machine": "balancer:win"}, {"machine": "office:vm"}]), "blocks", "copy",
                detail="{space:share}/App")
    recipe = kind.parse("app", given)
    assert kind.uses(recipe) == [("repository", "api"), ("balancer", "win"), ("space", "share")]
    moved = kind.follow(kind.follow(recipe, "space", "share", "new"), "balancer", "win", "w2")
    assert moved.block("copy").detail == "{space:new}/App" and moved.machines == ["balancer:w2", "office:vm"]


def test_the_arguments_keep_windows_paths():
    assert recipeops.words('/c "{sources}\\a b\\x.bat" C:\\d\\ it\'s', "x") == ["/c", "{sources}\\a b\\x.bat",
                                                                                "C:\\d\\", "it's"]
    with pytest.raises(ConfigError):
        recipeops.words('"open', "x")


@pytest.mark.parametrize("change, error", [
    (lambda d: d.update(product="a b"), "the product is"),
    (lambda d: d.update(blocks=[]), "at least one block"),
    (lambda d: row(d, "blocks", "tag", name="push"), "no name of its own"),
    (lambda d: row(d, "blocks", "merge", after="copy"), "loop|circle|each other"),
    (lambda d: row(d, "blocks", "push", after="nobody"), "no other block"),
    (lambda d: row(d, "blocks", "push", stages="release"), "its stages are"),
    (lambda d: row(d, "blocks", "passed", detail="build failures <= 0"), "no run block before it"),
    (lambda d: row(d, "blocks", "tests", files=""), "says no files"),
    (lambda d: row(d, "blocks", "copy", detail="here"), "where the files go"),
    (lambda d: row(d, "blocks", "copy", detail="/a/../b"), "where the files go"),
    (lambda d: row(d, "blocks", "push", after=""), "no merge before it"),
    (lambda d: d["steps"].pop(), "it has no step"),
    (lambda d: d["steps"].append({"block": "push", "script": "x.exe"}), "is no run block"),
    (lambda d: d.update(machines=[]), "has no machine"),
    (lambda d: d["blocks"].insert(0, {"name": "lib", "kind": "recipe"}), "name of another recipe"),
    (lambda d: d["blocks"].insert(0, {"name": "lib", "kind": "recipe", "detail": "app"}), "name of another recipe"),
    (lambda d: d["blocks"].append({"name": "lib", "kind": "recipe", "detail": "lib"}), "after the recipes it uses"),
    (lambda d: row(d, "steps", "build", args="{nowhere}"), "nowhere"),
    (lambda d: row(d, "steps", "build", args="{repo:web}\\x.bat"), "none of its repositories"),
    (lambda d: row(d, "steps", "build", script="{machine:A b}"), "nowhere|no place|names no variable"),
])
def test_what_a_recipe_refuses(change, error):
    given = data()
    change(given)
    with pytest.raises(ConfigError, match=error):
        RecipeType().parse("app", given)


async def setup(client, fake_vbox, tmp_path, monkeypatch, unit_exit=0):
    from .test_buildsources import remotes
    base = remotes(tmp_path, monkeypatch)
    given = fake_vbox()
    given["vms"][0].update(guest_user="uomnia", root_password="s3cret", scripts={
        "C:\\Windows\\System32\\cmd.exe": {"output": "sources"},
        "C:\\tools\\unit.exe": {"output": "unit tests", "exit": unit_exit, "creates_last_arg": True},
        "C:\\tools\\make.exe": {"output": "compiled", "creates_last_arg": True}})
    fake_vbox(vms=given["vms"])
    resp = await client.post(SAVE, headers=auth(), json={
        "name": "builder", "type": "vbox_windows", "values": {"vm": "debian13", "settle": 0},
        "guest_user": "uomnia", "guest_password": "s3cret", "variables": VARIABLES})
    assert resp.status_code == 200, resp.text
    client.settings.emails["admin"] = "admin@example.com"
    # the fake machine writes no junit: the counts are the test's
    monkeypatch.setattr(recipeops.flows, "junit_counts", lambda files: {
        "files": len(files), "tests": 4, "failures": unit_exit, "errors": 0, "skipped": 0, "passed": 4 - unit_exit})
    await save(client, "repository", "api", url="https://git.example.com/api.git", lines=[LINE])
    (tmp_path / "published").mkdir()
    await save(client, "space", "published", own_folder=str(tmp_path / "published"))
    await save(client, "recipe", "app", **data())
    return base


def head_of(base, ref):
    return sh("git", "-C", str(base / "api.git"), "rev-parse", ref)


async def test_the_three_stages_of_one_recipe(client, fake_vbox, tmp_path, monkeypatch):
    base = await setup(client, fake_vbox, tmp_path, monkeypatch)
    dev, main = head_of(base, "dev_2026"), head_of(base, "2026")
    # --- develop: no merge, no push, a tag
    ran = await done(client, "recipe", "app", "run", stage="develop")
    assert ran["status"] == "success", "\n".join(ran["lines"])
    result, blocks = ran["result"], ran["result"]["blocks"]
    version = result["version"]
    assert version.endswith(".1.1") and ran["title"] == "app (develop)" and ran["kind"] == "recipe"
    assert {b: s["status"] for b, s in blocks.items()} == {
        "merge": "passed", "tests": "success", "passed": "success", "build": "success", "push": "success",
        "tag": "success", "copy": "success"}
    assert result["sources"]["api"] == {"branch": "dev_2026", "commit": dev}
    assert (tmp_path / "published" / f"dev_App_{version}.exe").is_file()
    assert head_of(base, f"dev_App_{version}^{{commit}}") == dev and head_of(base, "2026") == main
    child = (await client.get(f"/api/jobs/{blocks['build']['job']}", headers=auth())).json()
    assert child["result"]["version"] == version and child["result"]["sources"]["api"]["commit"] == dev
    assert "tagged" not in child["result"] and child["source"] == "recipe app: manual: admin"
    assert "nothing to push" in "\n".join(ran["lines"])
    # how long each block took, with the phases of those of a machine; nothing of one passed
    assert set(buildhistory.load(client.settings.builds_dir, "app")[0]["times"]) == set(blocks) - {"merge"}
    assert all("since" not in s for s in blocks.values()) and "seconds" not in blocks["merge"]
    found = await ask(client, "recipe", "app", "run", "simulate", stage="test")
    # merge ran in no run yet
    assert any(x["text"].startswith("It takes about ") and "without merge" in x["text"]
               for x in found["lines"]) or any("not known yet" in x["text"] for x in found["lines"]), found
    # --- test: the develop branch merged into a new candidate, pushed after the build
    ran = await done(client, "recipe", "app", "run", stage="test")
    assert ran["status"] == "success", "\n".join(ran["lines"])
    version2, commit = ran["result"]["version"], ran["result"]["sources"]["api"]["commit"]
    assert version2.endswith(".1.2") and head_of(base, "2026_candidate") == commit
    assert head_of(base, f"test_App_{version2}^{{commit}}") == commit and head_of(base, "2026") == main
    lines = "\n".join(ran["lines"])
    assert lines.index("--- build: success") < lines.index("--- push: push")
    # --- production: the candidate into the branch, the file with the product's name
    ran = await done(client, "recipe", "app", "run", stage="production")
    assert ran["status"] == "success", "\n".join(ran["lines"])
    assert head_of(base, "2026") == head_of(base, "2026_candidate")
    assert (tmp_path / "published" / "App.exe").is_file()
    # the history: the numbers, and what the recipes that take its files read
    entries = buildhistory.load(client.settings.builds_dir, "app")
    assert [(e["kind"], e["status"]) for e in entries] == [(k, "success") for k in ("develop", "test", "production")]
    assert entries[0]["fingerprint"] and entries[0]["machine"] == "builder"
    other = builds.parse_build("other", {"build_on": ["builder"], "steps": ["x.exe"], "inputs": {"app": "app"},
                                         "repositories": {"api": {"url": "https://git.example.com/api.git",
                                                                  "branch": "2026"}}}).recipe
    taken = buildinputs.resolve(client.settings.builds_dir, other, "develop")
    assert taken[0]["version"] == version and taken[0]["commits"] == {"api": dev}
    # the pages: the drawing, the runs, the run's own page
    page = (await client.get("/objects/recipe/app", headers=auth())).text
    assert "Times" in page and "Forecast" in page and "Compile" in page and "A run takes" in page
    assert blocks["build"].get("expected") is None and "expected" in ran["result"]["blocks"]["build"]
    assert 'id="object-chart"' in page and version2 in page and f"dev_App_{version}.exe" in page
    page = (await client.get(f"/jobs/{ran['id']}", headers=auth())).text
    assert 'id="flow-chart"' in page and "window.OmniaFlowChart = " in page
    assert "app" in (await client.get("/objects/repository/api", headers=auth())).text


async def test_tests_that_fail_keep_every_branch_where_it_was(client, fake_vbox, tmp_path, monkeypatch):
    base = await setup(client, fake_vbox, tmp_path, monkeypatch, unit_exit=1)
    before = sh("git", "-C", str(base / "api.git"), "for-each-ref")
    ran = await done(client, "recipe", "app", "run", stage="test")
    assert ran["status"] == "failed"
    assert {b: s["status"] for b, s in ran["result"]["blocks"].items()} == {
        "merge": "success", "tests": "failed", "passed": "failed", "build": "skipped", "push": "skipped",
        "tag": "skipped", "copy": "skipped"}
    assert sh("git", "-C", str(base / "api.git"), "for-each-ref") == before
    assert not list((tmp_path / "published").iterdir())
    entry = buildhistory.load(client.settings.builds_dir, "app")[-1]
    # its number is used up all the same
    assert entry["status"] == "failed" and entry["version"].endswith(".1.1")


async def test_check_says_what_a_run_would_do_and_changes_nothing(client, fake_vbox, tmp_path, monkeypatch):
    base = await setup(client, fake_vbox, tmp_path, monkeypatch)
    found = await ask(client, "recipe", "app", "run", "simulate", stage="test")
    # no clone yet: the first run makes it
    assert found["possible"] and any("no clone of it yet" in x["text"] for x in found["lines"]), found
    assert (await done(client, "recipe", "app", "run", stage="develop"))["status"] == "success"
    before = sh("git", "-C", str(base / "api.git"), "for-each-ref")
    found = await ask(client, "recipe", "app", "run", "simulate", stage="test")
    texts = [x["text"] for x in found["lines"]]
    assert found["possible"], texts
    assert any(t.startswith("Version ") and t.endswith(".1.2") for t in texts)
    assert any("dev_2026 merged into it, no conflict" in t for t in texts) and "push: api pushed" in texts
    assert any(t.startswith("tag: test_App_") for t in texts) and "build: on builder" in texts
    assert sh("git", "-C", str(base / "api.git"), "for-each-ref") == before
    assert len(buildhistory.load(client.settings.builds_dir, "app")) == 1
    # a conflict is seen before the run
    from .test_buildsources import commit
    seed = base / "api_seed"
    sh("git", "checkout", "-q", "-B", "2026_candidate", "origin/2026", cwd=seed)
    commit(seed, "README", "another line\n", "a change on the candidate")
    sh("git", "push", "-q", "origin", "HEAD:2026_candidate", cwd=seed)
    found = await ask(client, "recipe", "app", "run", "simulate", stage="test")
    assert not found["possible"] and any("conflicts (README)" in x["text"] for x in found["lines"]), found


async def test_a_branch_that_moved_is_not_pushed(client, fake_vbox, tmp_path, monkeypatch):
    base = await setup(client, fake_vbox, tmp_path, monkeypatch)
    from .test_buildsources import commit
    seed, whole = base / "api_seed", recipeops.Recipes._run_block

    async def someone_pushes(self, job, recipe, block, *args):
        out = await whole(self, job, recipe, block, *args)
        if block.name == "build":
            sh("git", "checkout", "-q", "-B", "2026_candidate", "origin/2026", cwd=seed)
            commit(seed, "theirs", "x\n", "work of another")
            sh("git", "push", "-q", "origin", "HEAD:2026_candidate", cwd=seed)
        return out
    monkeypatch.setattr(recipeops.Recipes, "_run_block", someone_pushes)
    ran = await done(client, "recipe", "app", "run", stage="test")
    assert ran["status"] == "failed" and "moved while it ran" in ran["result"]["blocks"]["push"]["error"]
    assert ran["result"]["blocks"]["tag"]["status"] == "skipped"
    assert head_of(base, "2026_candidate") == sh("git", "rev-parse", "HEAD", cwd=seed)


async def test_a_merge_reaches_a_linked_machine_on_a_branch_of_the_run(client, fake_vbox, tmp_path, monkeypatch):
    """The linked OmniaCLI takes the sources by itself: what is not pushed
    is lent on a branch, away again when the run ends, well or not."""
    base = await setup(client, fake_vbox, tmp_path, monkeypatch)
    seen = {}

    async def linked(ctx, recipe):
        repositories, _ = await real(ctx, recipe)
        return repositories, [recipeops.MachineRef("vm", "office")]

    def build_job(build, source, **more):
        seen["refs"] = sh("git", "-C", str(base / "api.git"), "for-each-ref", "--format=%(refname) %(objectname)")
        seen["build"], seen["flow"] = build, more["flow"]
        raise recipeops.JobFailed("stopped here")
    from omniacli.objects import recipe as module
    real = module._ready
    monkeypatch.setattr(module, "_ready", linked)
    whole = recipeops.Recipes.run

    async def run(self, *args):
        self.build_job = build_job
        return await whole(self, *args)
    monkeypatch.setattr(recipeops.Recipes, "run", run)
    ran = await done(client, "recipe", "app", "run", stage="test")
    assert ran["status"] == "failed", ran
    commit = ran["result"]["sources"]["api"]["commit"]
    assert f"refs/heads/omniacli/{ran['id']} {commit}" in seen["refs"]
    assert [r.link for r in seen["build"].build_on] == ["office"] and seen["build"].recipe.type == "test"
    assert [c["commit"] for c in seen["flow"]["commits"].values()] == [commit]
    assert "omniacli/" not in sh("git", "-C", str(base / "api.git"), "for-each-ref")


async def test_who_may_run_it(client, fake_vbox, tmp_path, monkeypatch):
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    del client.settings.emails["admin"]
    found = await ask(client, "recipe", "app", "run", "simulate", stage="test")
    assert not found["possible"] and any("a user with an email" in x["text"] for x in found["lines"])
    ran = await done(client, "recipe", "app", "run", stage="test")
    assert ran["status"] == "failed" and "a user with an email" in ran["error"]
    assert buildhistory.load(client.settings.builds_dir, "app") == []
    # a repository, a line, a machine that are not there are refused at the save
    for change, error in (({"sources": [{"repository": "gone", "line": "2026"}], "steps": row(
            data(), "steps", "build", args="{output}\\app.exe")["steps"]}, "no repository gone"),
                          ({"sources": [{"repository": "api", "line": "2027"}]}, "no line 2027"),
                          ({"machines": [{"machine": "nobody"}]}, "no machine nobody"),
                          ({"machines": [{"machine": "balancer:none"}]}, "no balancer none")):
        resp = await client.post("/api/objects/recipe/save", headers=head(client), json={
            "original": "", "name": "b", "data": data(**change)})
        assert resp.status_code >= 400 and error in resp.text, resp.text


async def test_a_machine_that_cannot_be_used_says_why(client, fake_vbox, tmp_path, monkeypatch):
    """Not that it does not see the folder: VirtualBox itself did not answer."""
    from omniacli import vboxtype
    await setup(client, fake_vbox, tmp_path, monkeypatch)

    async def state(self, vm):
        return vboxtype.VmState("unknown", "the VirtualBox COM server is not running")
    monkeypatch.setattr(vboxtype.VBoxLinux, "state", state)
    ran = await done(client, "recipe", "app", "run", stage="develop")
    error = ran["result"]["blocks"]["tests"]["error"]
    assert ran["status"] == "failed" and "COM server is not running" in error and "does not see" not in error


def test_the_times_of_the_runs_and_the_forecast():
    recipe = RecipeType().parse("app", data())

    def entry(n, **more):
        return {"version": f"2026.1.{n}", "kind": "develop", "status": "success", "started": "2026-01-01T10:00:00",
                "finished": "2026-01-01T10:02:10", **more}

    def child(n, seconds, machine="a", status="success"):
        return entry(n, finished=f"2026-01-01T10:{seconds // 60:02d}:{seconds % 60:02d}", machine=machine,
                     status=status, phases=[{"id": "step1", "label": "Compile", "seconds": seconds - 2}])
    children = {"build": [child(1, 60), child(2, 100), child(3, 80), child(4, 5, status="failed"), child(5, 30, "b")]}
    # a run before the times were kept: only its machine's block is known
    entries = [entry(1), *(entry(n, times={"tag": {"status": "success", "seconds": n}}) for n in (2, 3, 4, 5))]
    runs = [recipetimes.of_run(e, children) for e in entries]
    assert set(runs[0]) == {"build"} and runs[1]["build"].parts == {"Compile": 98}
    expect = recipetimes.expected(runs, "a")
    # the median, on that machine, of the successes; elsewhere all of them
    assert (expect["build"].seconds, expect["build"].parts, expect["tag"].seconds) == (80, {"Compile": 78}, 3.5)
    assert recipetimes.expected(runs, "new")["build"].seconds == 70
    assert "tag" not in recipetimes.expected(runs, never=("tag",))
    seconds, unknown = recipetimes.whole(recipe.graph, expect, {"build", "tag", "copy"})
    assert (seconds, unknown) == (83.5, ["copy"])
    assert recipetimes.said(seconds, unknown) == "about 1 min 24 s, without copy"
    columns, rows = recipetimes.table(["build", "tag"], entries, runs, expect)
    assert columns[:3] == ["Block", "Forecast", "2026.1.5 develop"]
    assert rows[0] == ["build", "1 min 20 s", "30 s", "5 s (failed)", "1 min 20 s", "1 min 40 s", "1 min 00 s"]
    assert rows[1][0].strip() == "Compile" and rows[2][-1] == "–" and rows[3][2] == "2 min 10 s"
    # two blocks side by side count once
    graph = recipe_flows.Flow("x", {"a": "", "b": "", "c": ""}, [("a", "c"), ("b", "c")])
    took = {b: recipetimes.Took(s) for b, s in (("a", 10), ("b", 30), ("c", 5))}
    assert recipetimes.whole(graph, took, {"a", "b", "c"}) == (35, [])


def test_no_path_of_a_computer_is_in_a_recipe():
    kind = RecipeType()
    recipe = kind.parse("app", data(env="A={repo:api}\nL={local}\nU=https://example.com/x", python="{machine:py}",
                                    requirements="{repo:api}/req.txt"))
    assert recipeops.absolute(recipe) == []
    build = recipeops.build_of(recipe, recipe.block("build"), [builds.Repository("api", "https://e.com/x.git", "x")],
                               [recipeops.MachineRef("vm")]).recipe
    # {sep}: the machine's own, \\ in Windows, / in a Linux container
    assert build.env["A"] == "{sources}{sep}api" and build.venv.requirements == ["api/req.txt"]
    assert build.steps[0].args == ["/src", "{sources}{sep}api", "{output}\\app.exe"]
    from omniacli import buildsources
    assert builds.fill(build.env["A"], buildsources.places("app.build", "W")) == "W:\\app.build\\sources\\api"
    assert builds.fill(build.env["A"], buildsources.linux_places("app.build")) == "/builds/app.build/sources/api"
    assert builds.machine_variables(build) == {"make", "py"}
    moved = kind.follow(recipe, "repository", "api", "core")
    assert moved.env["A"] == "{repo:core}" and moved.requirements == ["{repo:core}/req.txt"]
    assert "{repo:core}" in moved.steps[1].args and moved.sources[0].folder == "api"
    for change in ({"python": "C:\\py.exe"}, {"python": "/usr/bin/python3"}, {"env": "A=D:/x"},
                   {"env": "A=\\\\host\\x"}, {"env": "A=/home/me/x"}):
        assert len(recipeops.absolute(kind.parse("app", data(**change)))) == 1, change
    for change in ({"script": "/bin/sh"}, {"args": "/OUT:C:\\x"}, {"args": '/c "cd /d E:\\x"'}):
        assert len(recipeops.absolute(kind.parse("app", row(data(), "steps", "build", **change)))) == 1, change
    assert recipeops.absolute(kind.parse("app", row(data(), "blocks", "copy", detail="/published")))


async def test_a_path_is_not_saved_and_a_missing_variable_is_said(client, fake_vbox, tmp_path, monkeypatch):
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    said = await save(client, "recipe", "app", original="app", expect=400,
                      **row(data(), "steps", "build", script="C:\\tools\\make.exe"))
    assert "no path of one computer" in said["error"] and "Compile" in said["error"]
    machine = {"original": "builder", "name": "builder", "type": "vbox_windows",
               "values": {"vm": "debian13", "settle": 0}}
    # a page of before gives no variables: they stay
    assert (await client.post(SAVE, headers=auth(), json=machine)).status_code == 200
    page = (await client.get("/objects/machine/builder", headers=auth())).text
    assert "{machine:make}" in page and "C:\\tools\\make.exe" in page
    assert (await client.post(SAVE, headers=auth(), json={**machine, "variables": "Bad Name=x"})).status_code == 400
    assert (await client.post(SAVE, headers=auth(), json={**machine, "variables": "unit=C:\\tools\\unit.exe"})
            ).status_code == 200
    found = await ask(client, "recipe", "app", "run", "simulate", stage="develop")
    assert any(x["level"] == "stop" and "builder has no variable make" in x["text"] for x in found["lines"]), found
    ran = await done(client, "recipe", "app", "run", stage="develop")
    assert ran["status"] == "failed" and ran["result"]["blocks"]["build"]["status"] == "failed"


LIB = {"product": "Lib", "sources": DATA["sources"], "machines": DATA["machines"],
       "blocks": [{"name": "merge", "kind": "merge"},
                  {"name": "build", "kind": "run", "after": "merge", "files": "*.exe"},
                  {"name": "push", "kind": "push", "after": "build"}, {"name": "tag", "kind": "tag", "after": "push"},
                  {"name": "copy", "kind": "copy", "after": "tag", "detail": "{space:published}/lib"}],
       "steps": [{"block": "build", "script": "{machine:make}", "args": "{output}\\lib.exe"}]}


async def with_lib(client):
    await save(client, "recipe", "lib", **LIB)
    given = row(data(), "blocks", "merge", after="lib")
    given["blocks"].insert(0, {"name": "lib", "kind": "recipe", "detail": "lib"})
    given["env"] = "LIB={inputs}\\lib"
    resp = await client.post("/api/objects/recipe/save", headers=head(client),
                             json={"original": "app", "name": "app", "data": given})
    assert resp.status_code == 200, resp.text
    return given


async def test_a_recipe_uses_another(client, fake_vbox, tmp_path, monkeypatch):
    base = await setup(client, fake_vbox, tmp_path, monkeypatch)
    given = await with_lib(client)
    builds_dir = client.settings.builds_dir
    versions = lambda name: [(e["version"].rsplit(".", 1)[-1], e["kind"], e["status"])  # noqa: E731
                             for e in buildhistory.load(builds_dir, name)]
    ran = await done(client, "recipe", "app", "run", stage="develop")
    assert ran["status"] == "success", "\n".join(ran["lines"])
    # never made: made now, a job of its own, its file in the inputs of the build
    lib = ran["result"]["blocks"]["lib"]
    child = (await client.get(f"/api/jobs/{lib['job']}", headers=auth())).json()
    assert child["title"] == "lib (develop)" and child["result"]["object"]["name"] == "lib"
    assert "never made in develop" in "\n".join(ran["lines"])
    first = lib["version"]
    assert (buildinputs.folder(builds_dir, "app.build") / "lib" / f"dev_Lib_{first}.exe").is_file()
    assert [i["version"] for i in buildhistory.load(builds_dir, "app")[-1]["inputs"]] == [first]
    # nothing changed: the last one is taken, and its time is not the time it takes
    ran = await done(client, "recipe", "app", "run", stage="develop")
    assert ran["status"] == "success" and ran["result"]["blocks"]["lib"]["taken"] == first
    assert versions("lib") == [("1", "develop", "success")]
    assert "lib" not in buildhistory.load(builds_dir, "app")[-1]["times"]
    texts = [x["text"] for x in (await ask(client, "recipe", "app", "run", "simulate", stage="develop"))["lines"]]
    assert f"lib: lib {first} is taken, its last build: nothing changed since" in texts
    # a new commit: made again
    from .test_buildsources import commit
    seed = base / "api_seed"
    commit(seed, "more", "x\n", "more work")
    sh("git", "push", "-q", "origin", "HEAD:dev_2026", cwd=seed)
    texts = [x["text"] for x in (await ask(client, "recipe", "app", "run", "simulate", stage="develop"))["lines"]]
    assert any(t.startswith(f"lib: lib is made now, new commits in api since {first}") for t in texts), texts
    assert "lib: lib, build: on builder" in texts
    ran = await done(client, "recipe", "app", "run", stage="develop")
    assert ran["result"]["blocks"]["lib"]["version"].endswith(".1.2"), "\n".join(ran["lines"])
    # its file is gone: made again; the recipe changed: made again
    (tmp_path / "published" / "lib" / f"dev_Lib_{ran['result']['blocks']['lib']['version']}.exe").unlink()
    ran = await done(client, "recipe", "app", "run", stage="develop")
    assert ran["result"]["blocks"]["lib"]["version"].endswith(".1.3") and "is gone" in "\n".join(ran["lines"])
    resp = await client.post("/api/objects/recipe/save", headers=head(client), json={
        "original": "lib", "name": "lib", "data": {**LIB, "env": "A=1"}})
    assert resp.status_code == 200, resp.text
    texts = [x["text"] for x in (await ask(client, "recipe", "app", "run", "simulate", stage="develop"))["lines"]]
    assert any("the recipe changed since" in t for t in texts)
    # test: the same repository merged and pushed by the one used, then nothing is left to merge
    ran = await done(client, "recipe", "app", "run", stage="test")
    assert ran["status"] == "success", "\n".join(ran["lines"])
    libs = buildhistory.load(builds_dir, "lib")[-1]
    assert libs["kind"] == "test" and libs["sources"]["api"]["commit"] == ran["result"]["sources"]["api"]["commit"]
    # used: not deleted, followed when renamed, never in a circle
    resp = await client.post("/api/objects/recipe/save", headers=head(client), json={
        "original": "lib", "name": "lib", "data": {**LIB, "blocks": [
            {"name": "app", "kind": "recipe", "detail": "app"}, {**LIB["blocks"][0], "after": "app"},
            *LIB["blocks"][1:]]}})
    assert resp.status_code >= 400 and "use each other" in resp.text
    kind = RecipeType()
    recipe = kind.parse("app", given)
    assert ("recipe", "lib") in kind.uses(recipe)
    assert kind.follow(recipe, "recipe", "lib", "base").block("lib").detail == "base"
    assert "recipe app" in (await client.get("/objects/recipe/lib", headers=auth())).text


async def test_what_is_not_pushed_of_a_recipe_used_stops_the_run(client, fake_vbox, tmp_path, monkeypatch):
    base = await setup(client, fake_vbox, tmp_path, monkeypatch)
    await with_lib(client)
    seed = base / "api_seed"
    resp = await client.post("/api/objects/repository/save", headers=head(client), json={
        "original": "api", "name": "api", "data": {"url": "https://git.example.com/api.git", "lines": [LINE],
                                                   "folders": [{"path": str(seed)}]}})
    assert resp.status_code == 200, resp.text
    sh("git", "remote", "set-url", "origin", "https://git.example.com/api.git", cwd=seed)
    (seed / "README").write_text("not committed\n")
    found = await ask(client, "recipe", "app", "run", "simulate", stage="develop")
    assert not found["possible"] and any(f"{seed} (dev_2026): 1 files changed" in x["text"] for x in found["lines"])
    ran = await done(client, "recipe", "app", "run", stage="develop")
    assert ran["status"] == "failed" and "nothing was started" in ran["error"]
    assert buildhistory.load(client.settings.builds_dir, "app") == []
    # the last build asked, and there is none: seen before it starts
    ran = await done(client, "recipe", "app", "run", stage="develop", unsent="last")
    assert ran["status"] == "failed" and "never made in develop" in ran["error"], "\n".join(ran["lines"])
    assert buildhistory.load(client.settings.builds_dir, "app") == []
    ran = await done(client, "recipe", "app", "run", stage="develop", unsent="pushed")
    assert ran["status"] == "success", "\n".join(ran["lines"])
    # with a build, it is taken whatever is new
    from .test_buildsources import commit
    commit(seed, "README", "pushed\n", "new")
    sh("git", "push", "-q", str(base / "api.git"), "HEAD:dev_2026", cwd=seed)
    ran = await done(client, "recipe", "app", "run", stage="develop", unsent="last")
    assert ran["result"]["blocks"]["lib"]["taken"].endswith(".1.1"), "\n".join(ran["lines"])
    # the recipe alone looks at no working copy: it takes what is pushed
    assert (await done(client, "recipe", "lib", "run", stage="develop"))["status"] == "success"


async def long(client, *args, **values):
    """done, for a run of several recipes: their builds wait for the one machine."""
    from .test_object_balancer import _job
    asked = await ask(client, *args, **values)
    for _ in range(10):
        try:
            return await _job(client, asked["job"])
        except AssertionError:
            continue
    raise AssertionError(f"{asked['job']} did not end in 120 s")


async def test_a_pull_uses_several_recipes_each_made_once(client, fake_vbox, tmp_path, monkeypatch):
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    await save(client, "recipe", "lib", **LIB)
    # two recipes that both use lib, and a suite that pulls the three
    for name in ("one", "two"):
        await save(client, "recipe", name, **{**LIB, "product": name.title(), "blocks": [
            {"name": "lib", "kind": "recipe", "detail": "lib"},
            {"name": "build", "kind": "run", "after": "lib", "files": "*.exe"},
            {"name": "copy", "kind": "copy", "after": "build", "detail": f"{{space:published}}/{name}"}],
            "steps": [{"block": "build", "script": "{machine:make}", "args": f"{{output}}\\{name}.exe"}]})
    suite = {"product": "Suite", "blocks": [{"name": "all", "kind": "pull", "detail": "one, two, lib"}]}
    await save(client, "recipe", "suite", **suite)
    builds_dir = client.settings.builds_dir
    texts = [x["text"] for x in (await ask(client, "recipe", "suite", "run", "simulate", stage="develop"))["lines"]]
    # lib is looked at once, where it is first needed
    assert texts.count("all: one is made now, no clone yet of api") == 1, texts
    assert "all: one, lib: lib is made now, no clone yet of api" in texts
    assert sum(t.endswith("lib, Version 2026.1.1") for t in texts) == 1, texts
    assert "all: two, lib: lib: made once in the run, as said above" in texts
    assert "all: lib: made once in the run, as said above" in texts
    ran = await long(client, "recipe", "suite", "run", stage="develop")
    assert ran["status"] == "success", "\n".join(ran["lines"])
    assert "lib is made now, never made in develop" in ran["result"]["plan"]
    # lib made once though three need it, and its build is in the inputs of both
    assert [e["status"] for e in buildhistory.load(builds_dir, "lib")] == ["success"]
    lib = buildhistory.load(builds_dir, "lib")[0]["version"]
    for name in ("one", "two"):
        assert [i["version"] for i in buildhistory.load(builds_dir, name)[-1]["inputs"]] == [lib]
    assert set(ran["result"]["blocks"]["all"]["versions"]) == {"one", "two", "lib"}
    assert {i["name"] for i in buildhistory.load(builds_dir, "suite")[-1]["inputs"]} == {"one", "two", "lib"}
    # nothing changed: all three taken, nothing made
    ran = await long(client, "recipe", "suite", "run", stage="develop")
    assert ran["status"] == "success" and "taken" in ran["result"]["blocks"]["all"], "\n".join(ran["lines"])
    assert len(buildhistory.load(builds_dir, "lib")) == len(buildhistory.load(builds_dir, "one")) == 1
    # followed when one is renamed; never twice the same input folder
    kind = RecipeType()
    recipe = kind.parse("suite", suite)
    assert kind.follow(recipe, "recipe", "two", "second").block("all").detail == "one, second, lib"
    assert ("recipe", "lib") in kind.uses(recipe)
    with pytest.raises(ConfigError, match="the files of two recipes"):
        kind.parse("suite", {**suite, "blocks": [*suite["blocks"], {"name": "lib", "kind": "recipe", "detail": "x"}]})
    for detail in ("", "one, one", "suite", "one, bad name"):
        with pytest.raises(ConfigError, match="names of other recipes"):
            kind.parse("suite", {**suite, "blocks": [{"name": "all", "kind": "pull", "detail": detail}]})


async def test_recipes_of_one_run_merge_a_repository_once(client, fake_vbox, tmp_path, monkeypatch):
    """Two recipes on the same repository, pulled together in test: one merge
    of it into its candidate for the whole run, built and pushed by both;
    the second finds it pushed already (before, its own merge was refused)."""
    base = await setup(client, fake_vbox, tmp_path, monkeypatch)
    for name in ("one", "two"):
        await save(client, "recipe", name, **{**LIB, "product": name.title(), "blocks": [
            *LIB["blocks"][:4], {**LIB["blocks"][4], "detail": f"{{space:published}}/{name}"}]})
    await save(client, "recipe", "suite", product="Suite",
               blocks=[{"name": "all", "kind": "pull", "detail": "one, two"}])
    ran = await long(client, "recipe", "suite", "run", stage="test")
    assert ran["status"] == "success", "\n".join(ran["lines"])
    builds_dir = client.settings.builds_dir
    commits = {buildhistory.load(builds_dir, n)[-1]["sources"]["api"]["commit"] for n in ("one", "two")}
    assert commits == {head_of(base, "2026_candidate")}
    lines = []
    for name in ("one", "two"):
        job = ran["result"]["blocks"]["all"]["jobs"][name] if "jobs" in ran["result"]["blocks"]["all"] else None
        lines += (await client.get(f"/api/jobs/{job}", headers=auth())).json()["lines"] if job else []
    if not lines:
        for entry in (await client.get("/api/jobs", headers=auth())).json()["jobs"]:
            if entry["title"] in ("one (test)", "two (test)"):
                lines += (await client.get(f"/api/jobs/{entry['id']}", headers=auth())).json()["lines"]
    said = "\n".join(lines)
    assert said.count("merged once for the whole run") == 1, said
    assert [e["status"] for e in buildhistory.load(builds_dir, "one")] == ["success"]
    assert [e["status"] for e in buildhistory.load(builds_dir, "two")] == ["success"]


async def test_a_recipe_made_meanwhile_by_another_run_is_taken(client, fake_vbox, tmp_path, monkeypatch):
    from .test_object_balancer import _job
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    await save(client, "recipe", "lib", **LIB)
    for name in ("one", "two"):
        await save(client, "recipe", name, **{**LIB, "product": name.title(), "sources": [], "steps": [], "blocks": [
            {"name": "lib", "kind": "recipe", "detail": "lib"}]})
    # two runs at once, both see lib never made: it is made by one, the other takes it
    started = [await ask(client, "recipe", name, "run", stage="develop") for name in ("one", "two")]
    ran = [await _job(client, s["job"]) for s in started]
    assert all(r["status"] == "success" for r in ran), ["\n".join(r["lines"]) for r in ran]
    assert [e["status"] for e in buildhistory.load(client.settings.builds_dir, "lib")] == ["success"]
    said = ["\n".join(r["lines"]) for r in ran]
    assert sum("made meanwhile by another run" in t for t in said) == 1, said


async def test_a_recipe_is_drawn_on_its_designer(client, fake_vbox, tmp_path, monkeypatch):
    """Its designer page, its toolbox, and where its blocks are drawn: kept,
    and not a change of what it is made of."""
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    await save(client, "recipe", "lib", **LIB)
    page = (await client.get("/design/recipe/app", headers=auth())).text
    assert 'id="rd-canvas"' in page and "OmniaFlowChart.editor" in page and '"toolbox"' in page
    assert (await client.get("/design/recipe", headers=auth())).status_code == 200
    assert (await client.get("/design/recipe/app", headers=auth("dev"))).status_code == 403
    assert (await client.get("/design/repository", headers=auth())).status_code == 404
    found = (await client.get("/api/objects/recipe/choices", headers=auth())).json()
    assert ["lib", ""] in [list(x) for x in found["toolbox"]["recipe"]] or ["lib", "lib"] in found["toolbox"]["recipe"]
    assert any(x[0] == "api" for x in found["toolbox"]["repository"])
    # Change… and New… open it
    assert 'href="/design/recipe/app"' in (await client.get("/objects/recipe/app", headers=auth())).text
    assert 'href="/design/recipe"' in (await client.get("/objects/recipe", headers=auth())).text
    kind = RecipeType()
    before = kind.parse("app", data())
    moved = kind.parse("app", data(layout={"merge": [40, 60], "gone": [1, 1], "tests": "x"}))
    assert moved.layout == {"merge": (40, 60)} and moved.fingerprint == before.fingerprint
    assert kind.to_dict(moved)["layout"] == {"merge": [40, 60]}
    resp = await client.post("/api/objects/recipe/save", headers=head(client), json={
        "original": "app", "name": "app", "data": data(layout={"merge": [40, 60]})})
    assert resp.status_code == 200, resp.text
    page = (await client.get("/objects/recipe/app", headers=auth())).text
    assert '"layout": {"merge": [40, 60]}' in page


async def asked_on(client, job: str, block: str) -> dict:
    """The run, once its block waits for an answer."""
    import asyncio
    for _ in range(400):
        data = (await client.get(f"/api/jobs/{job}", headers=auth())).json()
        if (data.get("result") or {}).get("blocks", {}).get(block, {}).get("asking"):
            return data
        await asyncio.sleep(0.05)
    raise AssertionError(f"{block} never asked")


@pytest.mark.parametrize("approve", [True, False])
async def test_an_approval_block_waits_for_an_admin(client, fake_vbox, tmp_path, monkeypatch, approve):
    """The answer is given on the run's page (job.html), by a logged-in admin."""
    from .test_object_balancer import _job
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    await save(client, "recipe", "asked", **data(
        blocks=[{"name": "ok", "kind": "approve", "detail": "1h Build it?"},
                {"name": "build", "kind": "run", "after": "ok", "files": "*.exe"}],
        steps=[s for s in DATA["steps"] if s["block"] == "build"]))
    job = (await ask(client, "recipe", "asked", "run", stage="develop"))["job"]
    running = await asked_on(client, job, "ok")
    assert running["result"]["blocks"]["ok"]["approve"] == "Build it?"
    assert running["result"]["blocks"]["build"]["status"] == "waiting"
    assert "/api/flows/runs/" in (await client.get(f"/jobs/{job}", headers=auth())).text
    resp = await client.post(f"/api/flows/runs/{job}/ok/answer", headers=auth("dev"), json={"approve": True})
    assert resp.status_code == 403
    resp = await client.post(f"/api/flows/runs/{job}/ok/answer", headers=auth(), json={"approve": approve})
    assert resp.status_code == 200, resp.text
    ran = await _job(client, job)
    blocks = ran["result"]["blocks"]
    assert blocks["ok"]["by"] == "admin" and "asking" not in blocks["ok"]
    if approve:
        assert ran["status"] == "success" and blocks["build"]["status"] == "success", "\n".join(ran["lines"])
    else:
        assert ran["status"] == "failed" and blocks["build"]["status"] == "skipped"
        assert blocks["ok"]["error"] == "refused by admin"
    resp = await client.post(f"/api/flows/runs/{job}/ok/answer", headers=auth(), json={"approve": True})
    assert resp.status_code == 404


async def test_an_approval_nobody_gives_fails_in_time(client, fake_vbox, tmp_path, monkeypatch):
    from .test_object_balancer import _job
    await setup(client, fake_vbox, tmp_path, monkeypatch)
    monkeypatch.setitem(recipe_flows.WITHIN_SECONDS, "m", 0.3)
    await save(client, "recipe", "late", **data(
        blocks=[{"name": "ok", "kind": "approve", "detail": "1m Go?"},
                {"name": "build", "kind": "run", "after": "ok", "files": "*.exe"}],
        steps=[s for s in DATA["steps"] if s["block"] == "build"]))
    ran = await _job(client, (await ask(client, "recipe", "late", "run", stage="develop"))["job"])
    blocks = ran["result"]["blocks"]
    assert blocks["ok"]["status"] == "failed" and blocks["ok"]["error"] == "nobody answered within 1m"
    assert blocks["build"]["status"] == "skipped"


async def test_omniacli_build_lists_and_runs_the_recipes(client, fake_vbox, tmp_path, monkeypatch):
    """omniacli build list|run, with a link token: the Recipe objects."""
    import argparse
    import io

    import httpx

    from omniacli import machinecli

    from .test_vbox import RELEASE_TOKEN
    await setup(client, fake_vbox, tmp_path, monkeypatch)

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
    assert code == 0 and out.splitlines() == ["app\t"], out
    code, out, err = await omniacli("run", "app", "--wait")
    assert code == 0, err
    assert "--- build: success" in out
    code, _, err = await omniacli("run", "nope")
    assert code == 2 and "nope" in err, err


async def test_a_copy_into_a_synced_space_syncs_it_with_its_links(tmp_path):
    """A copy block into a space of scope linked: that space (the folder
    written) synced with each of its links at once; a link that is not here,
    or a file not sent, fails the block. A local space is not synced."""
    import asyncio
    from types import SimpleNamespace

    from omniacli import sharesync
    from omniacli.jobs import Job, JobFailed
    from omniacli.spaceops import SpaceRefused

    asked = []

    class Spaces:
        errors = []

        def share(self, name):
            if name == "gone":
                raise SpaceRefused("no shared space gone")
            return SimpleNamespace(scope="local" if name == "mine" else "linked", links=["dev", "office"])

        def root(self, name):
            return tmp_path / name

        def allow(self, who, name, right):
            pass

        async def sync(self, job, name, link, user, under=""):
            asked.append((name, link.name, user, under))
            return sharesync.Summary(sent=1, errors=list(self.errors))

    settings = SimpleNamespace(link_targets={"dev": SimpleNamespace(name="dev"),
                                             "office": SimpleNamespace(name="office")}, builds_dir=tmp_path)
    recipes = recipeops.Recipes(settings, None, Spaces(), None, None, None, asyncio.Lock())
    job, who = Job("j", "t", [], "test"), SimpleNamespace(name="admin")
    block = recipeops.Block("copy", recipeops.COPY, files="*.deb", detail="{space:out}/OmniaCLI")
    assert await recipes._sync_copy(job, block, who) == ["synced with dev", "synced with office"]
    assert asked == [("out", "dev", "admin", "OmniaCLI"), ("out", "office", "admin", "OmniaCLI")]
    assert "--- the shared space out/OmniaCLI: synced with dev" in job.lines[0]
    asked.clear()
    for detail in ("{space:mine}", "{space:gone}", str(tmp_path / "folder")):
        assert await recipes._sync_copy(job, recipeops.Block("copy", recipeops.COPY, detail=detail), who) == []
    assert asked == []
    Spaces.errors = ["a.deb: refused"]
    with pytest.raises(JobFailed, match="1 files of out/OmniaCLI not synced with dev: a.deb: refused"):
        await recipes._sync_copy(job, block, who)
    # Check says it
    would = await recipes._block_would(None, block, "develop", "2026.1.1", [], [], [], who)
    assert would[-1] == ("later", "then out synced with dev, office"), would
    Spaces.errors = []
    del settings.link_targets["office"]
    with pytest.raises(JobFailed, match="synced with office, which is no link of this OmniaCLI"):
        await recipes._sync_copy(job, block, who)
    would = await recipes._block_would(None, block, "develop", "2026.1.1", [], [], [], who)
    assert would == [("stop", "the shared space out is synced with office, which is no link of this OmniaCLI")]


async def test_a_link_that_does_not_answer_may_be_passed(tmp_path):
    """A copy whose if_down is "go on": the link is said and the others are
    synced; what a link refuses still fails the block, and so does a link
    that does not answer without it."""
    import asyncio
    from types import SimpleNamespace

    import httpx

    from omniacli import sharesync
    from omniacli.jobs import Job, JobFailed

    dev, office = SimpleNamespace(name="dev"), SimpleNamespace(name="office")

    class Spaces:
        failed = sharesync._failed(dev, httpx.ConnectError("All connection attempts failed"))

        def share(self, name):
            return SimpleNamespace(scope="linked", links=["dev", "office"])

        def root(self, name):
            return tmp_path / name

        def allow(self, who, name, right):
            pass

        async def sync(self, job, name, link, user, under=""):
            if link is dev:
                raise self.failed
            return sharesync.Summary(sent=1)
    recipes = recipeops.Recipes(SimpleNamespace(link_targets={"dev": dev, "office": office}, builds_dir=tmp_path),
                                None, Spaces(), None, None, None, asyncio.Lock())
    job = Job("j", "t", [], "test")
    block = recipeops.Block("copy", recipeops.COPY, files="*.deb", detail="{space:out}/x", if_down=recipeops.GO_ON)
    assert await recipes._sync_copy(job, block, None) == ["NOT synced with dev: it does not answer",
                                                          "synced with office"]
    assert any("WARNING: out/x is not synced with dev" in str(line) for line in job.lines)
    assert "passed when it does not answer" in (await recipes._block_would(
        None, block, "develop", "2026.1.1", [], [], [], None))[-1][1]
    with pytest.raises(JobFailed, match="dev: cannot connect"):
        await recipes._sync_copy(job, recipeops.Block("copy", recipeops.COPY, detail="{space:out}/x"), None)
    Spaces.failed = JobFailed("dev: it refused")
    with pytest.raises(JobFailed, match="it refused"):
        await recipes._sync_copy(job, block, None)


async def test_the_machines_in_the_order_of_the_list(tmp_path):
    """machine_order listed: the first that can be used, busy too, alone, so
    that a build does not take one of this OmniaCLI before it; the next one
    only when it cannot. Without it the machines stay as they were."""
    import asyncio
    from types import SimpleNamespace

    from omniacli.jobs import Job, JobFailed
    from omniacli.machinebalance import BUSY, FREE, OUT, Candidate

    there, here = recipeops.MachineRef("vm", "office"), recipeops.MachineRef("vm", "")
    states = {}

    async def look(refs, user):
        return [Candidate(r, *states[r.link or "here"], load=10) for r in refs]
    recipes = recipeops.Recipes(None, None, None, SimpleNamespace(look=look), None, None, asyncio.Lock())
    job = Job("j", "t", [], "test")

    async def taken(there_is, here_is=(FREE, ""), order=recipeops.LISTED):
        states.update(office=there_is, here=here_is)
        return await recipes.ordered([there, here], "", order, job)
    assert await taken((FREE, "")) == [there]
    assert await taken((BUSY, "a job")) == [there]
    assert job.lines == []
    assert await taken((OUT, "cannot connect")) == [here]
    assert "office:vm is left out (cannot connect): vm is the next of the list" in str(job.lines[-1])
    with pytest.raises(JobFailed, match="no machine can do it: office:vm: cannot connect; vm: gone"):
        await taken((OUT, "cannot connect"), (OUT, "gone"))
    assert await taken((FREE, ""), order="") == [here, there]

    recipe = RecipeType().parse("app", data(machines=[{"machine": "office:vm"}, {"machine": "vm"}],
                                            machine_order="listed"))
    build = next(b for b in recipe.blocks if b.kind == recipeops.RUN)

    async def would():
        return await recipes._block_would(recipe, build, "develop", "2026.1.1", [], [there, here], [], None)
    recipes.settings = SimpleNamespace(builds_dir=tmp_path)
    states.update(office=(OUT, "cannot connect"), here=(FREE, ""))
    assert (await would())[:2] == [("warn", "office:vm is left out: cannot connect"), ("ok", "on vm")]
    states.update(office=(BUSY, "a job"))
    assert (await would())[0] == ("warn", "waits for office:vm: a job")


def test_the_new_choices_are_read_written_and_checked():
    plain = RecipeType().parse("app", data())
    assert "machine_order" not in RecipeType().to_dict(plain)
    given = data(machine_order="listed")
    next(b for b in given["blocks"] if b["kind"] == "copy")["if_down"] = "go on"
    recipe = RecipeType().parse("app", given)
    written = RecipeType().to_dict(recipe)
    assert written["machine_order"] == "listed" and [b.get("if_down") for b in written["blocks"]
                                                     if b["kind"] == "copy"] == ["go on"]
    assert RecipeType().to_dict(RecipeType().parse("app", written)) == written
    with pytest.raises(ConfigError, match="machine_order is listed or nothing"):
        RecipeType().parse("app", data(machine_order="random"))
    wrong = data()
    next(b for b in wrong["blocks"] if b["kind"] == "run")["if_down"] = "go on"
    with pytest.raises(ConfigError, match="of a copy only"):
        RecipeType().parse("app", wrong)
