"""The build definitions (omniacli/builds.py) and the machines' role."""

import pytest
import yaml

from omniacli import builds, virtualmachines
from omniacli.config import ConfigError
from omniacli.virtualmachines import MachineRef


def full():
    return {
        "label": "api",
        "build_on": ["build-windows", "office:build-windows"],
        "install_on": ["test-sw", {"vm": "test-se", "link": "office"}],
        "script": {"program": "/srv/api/Setup/release.py", "args": ["test"], "cwd": "/srv/api"},
        "output": "/srv/share/Software/OmniaSolutions/api",
        "install": {"in_machine": "Z:\\Software\\OmniaSolutions\\api", "installers": "*.exe",
                    "script": "C:\\tools\\install.bat", "args": ["{installer}", "/quiet"]},
        "actions": {
            "before_build": "/usr/local/bin/notify 'build starts'",
            "after_build": {"program": "/usr/local/bin/notify", "args": ["built"], "timeout": 60},
            "before_install": {"script": "C:\\tests\\close.bat"},
            "after_install": {"script": "C:\\tests\\smoke.bat", "args": "-q", "timeout": 600},
        },
    }


def test_a_full_build_is_read():
    b = builds.parse_build("api", full())
    assert b.build_on == [MachineRef("build-windows"), MachineRef("build-windows", "office")]
    assert b.install_on == [MachineRef("test-sw"), MachineRef("test-se", "office")]
    assert b.script.program == "/srv/api/Setup/release.py" and b.script.args == ["test"]
    assert b.script.timeout == builds.DEFAULT_BUILD_TIMEOUT and b.script.cwd == "/srv/api"
    assert b.host_actions["before_build"].args == ["build starts"]
    assert b.host_actions["after_build"].timeout == 60
    assert b.machine_actions["before_install"].script == "C:\\tests\\close.bat"
    assert b.machine_actions["after_install"].args == ["-q"]
    assert b.machine_actions["after_install"].timeout == 600
    assert b.key == "build/api"
    assert b.install.command("api-1.exe") == ("C:\\tools\\install.bat",
                                              ["Z:\\Software\\OmniaSolutions\\api\\api-1.exe", "/quiet"])
    with_machine = builds.parse_install({"in_machine": "/o", "args": ["-Installer", "{installer}", "-Vm", "{machine}"]}, "x")
    assert with_machine.command("a.exe", "test-sw") == ("/o/a.exe", ["-Installer", "/o/a.exe", "-Vm", "test-sw"])
    plain = builds.parse_install({"in_machine": "/mnt/out/"}, "x")
    assert plain.command("a.deb") == ("/mnt/out/a.deb", [])


def test_install_on_needs_output_and_install():
    data = full()
    del data["install"]
    with pytest.raises(ConfigError, match="install_on needs output"):
        builds.parse_build("api", data)
    data = {**full(), "install_on": [], "actions": {}}
    with pytest.raises(ConfigError, match="install with no machine"):
        builds.parse_build("api", data)
    with pytest.raises(ConfigError, match="no in_machine"):
        builds.parse_build("api", {**full(), "install": {"installers": "*.exe"}})
    with pytest.raises(ConfigError, match="no folder"):
        builds.parse_build("api", {**full(), "install": {"in_machine": "Z:", "installers": "x/*.exe"}})


def test_a_build_is_written_back_as_it_was_read(tmp_path):
    path = tmp_path / "builds.yaml"
    builds.save(path, {"api": builds.parse_build("api", full()),
                       "small": builds.parse_build("small", {"build_on": "b", "script": "/x/build.sh"})})
    data = yaml.safe_load(path.read_text())
    assert list(data) == ["api", "small"]
    assert data["small"] == {"build_on": ["b"], "script": {"program": "/x/build.sh"}}
    assert data["api"]["build_on"] == ["build-windows", "office:build-windows"]
    assert data["api"]["install_on"] == ["test-sw", "office:test-se"]
    assert data["api"]["install"] == {"in_machine": "Z:\\Software\\OmniaSolutions\\api", "installers": "*.exe",
                                      "script": "C:\\tools\\install.bat", "args": ["{installer}", "/quiet"]}
    assert data["api"]["actions"]["after_build"] == {"program": "/usr/local/bin/notify", "args": ["built"],
                                                     "timeout": 60}
    again = builds.load(path)
    assert again["api"] == builds.parse_build("api", full())


def test_no_file_is_no_build(tmp_path):
    assert builds.load(tmp_path / "builds.yaml") == {}


@pytest.mark.parametrize("change, message", [
    ({"build_on": []}, "build_on names no machine"),
    ({"build_on": ["a", "a"]}, "names a twice"),
    ({"script": ""}, "no script"),
    ({"script": "release.py"}, "absolute path"),
    ({"script": {"program": "/x", "cwd": "rel"}}, "cwd is an absolute path"),
    ({"script": {"program": "/x", "timeout": 0}}, "timeout from 1"),
    ({"output": "rel"}, "output is an absolute path"),
    ({"actions": {"after_test": "/x"}}, "no moment after_test"),
    ({"install_on": [], "install": None, "actions": {"after_install": "C:\\x.bat"}},
     "with no machine in install_on"),
    ({"install_on": ["bad name"]}, "letters, digits"),
    ({"colour": "red"}, "no key colour"),
])
def test_wrong_builds_are_refused(change, message):
    with pytest.raises(ConfigError, match=message):
        builds.parse_build("api", {**full(), **change})


def test_a_wrong_build_name_is_refused():
    with pytest.raises(ConfigError, match="a build's name"):
        builds.parse_build("a b", full())


def vm(name, role=""):
    return virtualmachines.VirtualMachine(name=name, type="vbox_windows", role=role)


def test_the_machines_a_build_names_are_checked():
    b = builds.parse_build("api", full())
    vms = {"build-windows": vm("build-windows", "build"), "test-sw": vm("test-sw")}
    assert builds.check_machines({"api": b}, vms, {"office"}) == []
    assert builds.check_machines({"api": b}, {"build-windows": vm("build-windows", "test")}, set()) == [
        "api: build_on build-windows: a test machine",
        "api: build_on build-windows on office: no link office",
        "api: install_on test-sw: no machine of this OmniaCLI",
        "api: install_on test-se on office: no link office",
    ]


def test_a_machine_has_a_role():
    m = virtualmachines.parse_machine("b", {"type": "nope", "role": "build"}, {})
    assert m.role == "build"
    assert virtualmachines.to_dict(m)["role"] == "build"
    assert virtualmachines.parse_machine("b", {"type": "nope"}, {}).role == ""
    with pytest.raises(ConfigError, match="role is build or test"):
        virtualmachines.parse_machine("b", {"type": "nope", "role": "builder"}, {})


def recipe():
    return {
        "label": "api tray",
        "build_on": ["build-windows", "office:build-windows"],
        "repositories": {
            "api": {"url": "https://git.example.com/api.git", "branch": "2026", "dev_branches": ["dev_2026"]},
            "OdooQtUi": {"url": "https://git.example.com/OdooQtUi.git", "branch": "2026"},
        },
        "venv": {"python": "C:\\Python312\\python.exe", "requirements": ["api/requirements_client.txt"]},
        "tools": ["vc_runtime/14.44"],
        "services": ["plm-build"],
        "steps": [
            {"script": "C:\\Windows\\System32\\cmd.exe", "label": "tray", "timeout": 7200,
             "args": ["/c", "{sources}\\api\\Setup\\build_tray.bat", "{python}", "{output}"]},
            "{python}",
        ],
        "results": "*.exe",
        "publish": "/srv/share/Software/OmniaSolutions/api",
    }


def test_a_recipe_is_read_and_written_back(tmp_path):
    b = builds.parse_build("api-tray", recipe())
    assert b.script is None and b.recipe is not None
    r = b.recipe
    assert [x.name for x in r.repositories] == ["api", "OdooQtUi"]
    assert r.repositories[0].dev_branches == ["dev_2026"] and r.repositories[1].dev_branches == []
    # the test branch: <branch>_candidate unless named
    assert r.repositories[0].candidate == "2026_candidate" and "candidate_branch" not in r.repositories[0].to_dict()
    named = builds.parse_repositories({"api": {"url": "https://h/a.git", "branch": "2026",
                                               "candidate_branch": "rc_2026"}}, "t")[0]
    assert named.candidate == "rc_2026" and named.to_dict()["candidate_branch"] == "rc_2026"
    # naming the default keeps nothing
    same = builds.parse_repositories({"api": {"url": "https://h/a.git", "branch": "2026",
                                              "candidate_branch": "2026_candidate"}}, "t")[0]
    assert same.candidate == "2026_candidate" and "candidate_branch" not in same.to_dict()
    assert r.venv.requirements == ["api/requirements_client.txt"]
    assert r.steps[0].args[1] == "{sources}\\api\\Setup\\build_tray.bat" and r.steps[0].timeout == 7200
    assert r.steps[1].script == "{python}" and r.results == "*.exe"
    path = tmp_path / "builds.yaml"
    builds.save(path, {"api-tray": b})
    data = yaml.safe_load(path.read_text())["api-tray"]
    assert "script" not in data and "sync" not in data
    assert data["repositories"]["OdooQtUi"] == {"url": "https://git.example.com/OdooQtUi.git", "branch": "2026"}
    assert data["steps"][1] == {"script": "{python}"}
    assert builds.load(path)["api-tray"] == b


def test_a_recipe_installs_what_it_published():
    b = builds.parse_build("api-tray", {**recipe(), "install_on": ["test-sw"],
                                        "install": {"in_machine": "Z:\\out"}})
    assert b.install_on == [MachineRef("test-sw")]
    with pytest.raises(ConfigError, match="install_on needs publish"):
        builds.parse_build("api-tray", {**recipe(), "publish": "", "install_on": ["test-sw"],
                                        "install": {"in_machine": "Z:\\out"}})


def test_places_are_filled():
    places = {"sources": "W:\\b\\sources", "python": "C:\\v\\python.exe"}
    assert builds.fill("{sources}\\api\\x.bat", places) == "W:\\b\\sources\\api\\x.bat"
    assert builds.fill("{python} -m {other}", places) == "C:\\v\\python.exe -m {other}"


@pytest.mark.parametrize("change, message", [
    ({"script": "/x/build.sh"}, "by a script \\(script\\) or by a recipe"),
    ({"sync": ["share"]}, "not both"),
    ({"repositories": {}}, "needs repositories"),
    ({"steps": []}, "needs steps"),
    ({"steps": "C:\\x.bat"}, "steps is a list"),
    ({"repositories": {"a b": {"url": "https://h/a.git", "branch": "x"}}}, "a repository's name"),
    ({"repositories": {"api": {"url": "https://me:secret@h/a.git", "branch": "x"}}}, "no user or token"),
    ({"repositories": {"api": {"url": "git@h:a.git", "branch": "x"}}}, "https://"),
    ({"repositories": {"api": {"url": "https://h/a.git", "branch": ""}}}, "not a branch name"),
    ({"repositories": {"api": {"url": "https://h/a.git", "branch": "x", "dev_branches": ["x"]}}}, "branch named twice"),
    ({"repositories": {"api": {"url": "https://h/a.git", "branch": "x", "dev_branches": ["x_candidate"]}}},
     "test x_candidate, develop x_candidate"),
    ({"repositories": {"api": {"url": "https://h/a.git", "branch": "x", "candidate_branch": "x"}}},
     "branch named twice"),
    ({"repositories": {"api": {"url": "https://h/a.git", "branch": "x", "candidate_branch": "a..b"}}},
     "not a branch name"),
    ({"repositories": {"api": {"url": "https://h/a.git", "branch": "x", "tag": "y"}}}, "no key tag"),
    ({"venv": {"python": ""}}, "no python"),
    ({"venv": {"python": "py", "requirements": ["other/req.txt"]}}, "not in a repository of the recipe"),
    ({"venv": {"python": "py", "requirements": ["api/../../etc/passwd"]}}, "a path inside the folder"),
    ({"venv": {"python": "py", "requirements": ["C:/req.txt"]}}, "a path inside the folder"),
    ({"venv": None}, "\\{python\\} with no venv"),
    ({"env": {"1BAD": "x"}}, "a variable's name"),
    ({"env": {"X": "{nowhere}"}}, "no place \\{nowhere\\}"),
    ({"venv": None, "steps": ["C:\\x.bat"], "env": {"V": "{venv}"}}, "\\{venv\\} with no venv"),
    ({"steps": [{"script": "{home}\\x.bat"}]}, "no place \\{home\\}"),
    ({"tools": ["/opt/sdk"]}, "a path inside the folder"),
    ({"services": ["bad name"]}, "not a server's name"),
    ({"results": "out/*.exe"}, "no folder"),
    ({"publish": "share/api"}, "publish is an absolute path"),
    ({"first_number": 0}, "first_number is a whole number"),
    ({"first_number": "seven"}, "first_number is a whole number"),
    ({"first_number": 100000}, "first_number is a whole number"),
    ({"first_number": True}, "first_number is a whole number"),
])
def test_wrong_recipes_are_refused(change, message):
    with pytest.raises(ConfigError, match=message):
        builds.parse_build("api-tray", {**recipe(), **change})


def test_the_examples_of_the_module_are_valid():
    text = builds.__doc__[builds.__doc__.index("    api:\n"):]
    data = yaml.safe_load("\n".join(line[4:] for line in text.splitlines()))
    assert sorted(data) == ["api", "api-tray"]
    for name, value in data.items():
        b = builds.parse_build(name, value)
        assert builds.parse_build(name, builds.to_dict(b)) == b


def test_versions_are_numbered_by_year(tmp_path):
    """<year>.1.<n>: one above every number of that year, whatever else the
    history holds; a version twice is refused."""
    from omniacli import buildhistory

    assert buildhistory.next_version([], 2026) == "2026.1.1"
    entries = [{"version": "2026.1.4"}, {"version": "2026.1.12"}, {"version": "2025.1.40"}, {"version": "x"}, {}]
    assert buildhistory.next_version(entries, 2026) == "2026.1.13"
    assert buildhistory.next_version(entries, 2027) == "2027.1.1"
    # first_number: never below it, and above it the history goes on
    assert buildhistory.next_version([], 2026, 7) == "2026.1.7"
    assert buildhistory.next_version(entries, 2026, 7) == "2026.1.13"
    assert buildhistory.next_version([{"version": "2026.1.7"}], 2026, 7) == "2026.1.8"
    assert buildhistory.valid("2026.1.7") and not buildhistory.valid("0.2.260") and not buildhistory.valid("2026.1.7a")
    first = buildhistory.start(tmp_path, "api", "job1", "develop")
    assert first.endswith(".1.1")
    assert buildhistory.start(tmp_path, "api", "job2", "production").endswith(".1.2")
    with pytest.raises(ValueError, match="already has a build"):
        buildhistory.start(tmp_path, "api", "job3", "test", first)
    buildhistory.finish(tmp_path, "api", first, "success", {"machine": "vm", "sources": {"a": {"commit": "c"}}})
    kept = buildhistory.load(tmp_path, "api")
    assert [(e["version"], e["status"], e["job"]) for e in kept] == [
        (first, "success", "job1"), (first[:-1] + "2", "running", "job2")]
    assert kept[0]["machine"] == "vm" and kept[0]["sources"] == {"a": {"commit": "c"}} and "finished" in kept[0]
    assert [buildhistory.kind_of(e) for e in kept] == ["develop", "production"]
    # before the kinds: {"test": true} took the newest commits, as develop now
    assert buildhistory.kind_of({"test": True}) == "develop" and buildhistory.kind_of({"test": False}) == "production"
    # a recipe with no history
    assert buildhistory.load(tmp_path, "other") == []


def test_a_build_expects_the_time_of_the_last_ones_on_its_machine():
    """Each phase expects the median of the last successful builds on the
    same machine; the job's percent and time left come from them; a phase
    past its time is nearly done, never done."""
    from types import SimpleNamespace as NS

    from omniacli import buildhistory

    recipe = NS(venv=None, steps=[NS(label="compile"), NS(label="")], publish="/pub")
    phases = buildhistory.recipe_phases(recipe, remote="office")
    assert [p["id"] for p in phases] == ["sources", "machine", "step1", "step2", "download", "publish"]
    assert phases[2]["label"] == "compile" and phases[3]["label"] == "Step 2"
    assert [p["id"] for p in buildhistory.recipe_phases(NS(venv=object(), steps=[], publish=""), install=True)] == [
        "sources", "machine", "venv", "install"]

    def entry(machine, status, step1):
        return {"machine": machine, "status": status,
                "phases": [{"id": "sources", "label": "Sources", "seconds": 10},
                           {"id": "step1", "label": "compile", "seconds": step1}]}
    entries = [entry("a", "success", 1000)] + [entry("a", "success", s) for s in (100, 200, 300, 400, 500)] + [
        entry("a", "failed", 9), entry("b", "success", 50)]
    # the last 5 successful on a: 100..500, the median 300; the oldest left out
    assert buildhistory.expected(entries, "a") == {"sources": 10, "step1": 300}
    assert buildhistory.expected(entries, "b") == {"sources": 10, "step1": 50}
    assert buildhistory.expected(entries, "c") == {}

    steps = [{"id": "sources", "label": "Sources"}, {"id": "step1", "label": "compile"}]
    progress = buildhistory.plan(steps, {"sources": 10, "step1": 300})
    assert progress["steps"][1]["expected"] == 300
    buildhistory.enter(progress, "sources", now=1000)
    assert buildhistory.estimate(progress, now=1005) == (1, 305)
    buildhistory.enter(progress, "step1", now=1012)
    assert progress["took"] == {"sources": 12}
    assert buildhistory.estimate(progress, now=1012 + 150) == (51, 150)
    # past its time: 99% of it, and the job never reaches 100
    pct, left = buildhistory.estimate(progress, now=1012 + 900)
    assert pct == 99 and left < 5
    buildhistory.close(progress, now=1400)
    assert progress["took"]["step1"] == 388 and progress["since"] is None
    # a phase the history does not know: no percent
    assert buildhistory.estimate(buildhistory.plan(steps, {"sources": 10})) is None


def test_a_recipe_names_its_results_by_kind_of_build():
    """product: each result published under the name of its kind (names
    over NAMES); refused: a folder, a place not filled in, a kind that is
    not, names without product, product without publish."""
    base = {"build_on": ["b"], "steps": ["C:\\x.bat"], "publish": "/pub",
            "repositories": {"api": {"url": "https://h/api.git", "branch": "2026"}}}
    plain = builds.parse_build("t", base).recipe
    assert plain.published_name("production", "2026.1.7", "setup_1.exe") == "setup_1.exe"
    b = builds.parse_build("t", {**base, "product": "ApiCadTrayManager",
                                 "names": {"test": "candidate_{product}_{version}{ext}",
                                           "production": "{product}{ext}"}})
    r = b.recipe
    assert r.names == {"test": "candidate_{product}_{version}{ext}"}  # a default is not kept
    assert r.published_name("develop", "2026.1.7", "ApiCadTrayManager_0.2_x.exe") == \
        "dev_ApiCadTrayManager_2026.1.7.exe"
    assert r.published_name("test", "2026.1.7", "x.exe") == "candidate_ApiCadTrayManager_2026.1.7.exe"
    assert r.published_name("production", "2026.1.7", "x.exe") == "ApiCadTrayManager.exe"
    assert r.published_name("develop", "2026.1.7", "srv.tar.gz") == "dev_ApiCadTrayManager_2026.1.7.tar.gz"
    assert r.published_name("production", "2026.1.7", "noext") == "ApiCadTrayManager"
    again = builds.parse_build("t", builds.to_dict(b)).recipe
    assert (again.product, again.names) == (r.product, r.names)
    for more, why in (({"product": "P", "names": {"test": "x/{product}"}}, "no folder"),
                      ({"product": "P", "names": {"test": "{prodct}{ext}"}}, "are filled in"),
                      ({"product": "P", "names": {"test": "{product}{ext"}}, "are filled in"),
                      ({"product": "P", "names": {"release": "x"}}, "no kind of build release"),
                      ({"names": {"test": "x{ext}"}}, "names needs product"),
                      ({"product": "a b"}, "product is a name"),
                      ({"product": "P", "publish": ""}, "publish is needed")):
        with pytest.raises(ConfigError, match=why):
            builds.parse_build("t", {**base, **more})
    # what goes to a linked OmniaCLI: no names (publishing stays here)
    assert "product" not in builds.linked_recipe(b, "vm") and "names" not in builds.linked_recipe(b, "vm")


def test_a_recipe_says_where_each_kind_uploads():
    base = {"build_on": ["b"], "steps": ["C:\\x.bat"], "publish": "/pub",
            "repositories": {"api": {"url": "https://h/api.git", "branch": "2026"}}}
    b = builds.parse_build("t", {**base, "upload": {"test": "download-omnia:candidate",
                                                    "production": "download-omnia:stable", "develop": ""}})
    assert b.recipe.upload == {"test": "download-omnia:candidate", "production": "download-omnia:stable"}
    assert builds.parse_build("t", builds.to_dict(b)).recipe.upload == b.recipe.upload
    assert "upload" not in builds.linked_recipe(b, "vm")
    for more, why in (({"upload": {"test": "download-omnia"}}, "<destination>:<channel>"),
                      ({"upload": {"release": "a:b"}}, "no kind of build release"),
                      ({"upload": "a:b"}, "a mapping of kind"),
                      ({"upload": {"test": "a:b"}, "publish": ""}, "publish is needed")):
        with pytest.raises(ConfigError, match=why):
            builds.parse_build("t", {**base, **more})


def test_a_recipe_keeps_its_first_number(tmp_path):
    """first_number: kept when it is not 1, read back, given to the first
    build; a linked OmniaCLI does not get it (this one numbers the build)."""
    from omniacli import buildhistory

    b = builds.parse_build("mc", {**recipe(), "first_number": "7"})
    assert b.recipe.first_number == 7
    assert builds.to_dict(b)["first_number"] == 7
    assert "first_number" not in builds.linked_recipe(b, "build-windows")
    assert "first_number" not in builds.to_dict(builds.parse_build("mc", recipe()))
    assert builds.parse_build("mc", {**recipe(), "first_number": None}).recipe.first_number == 1
    path = tmp_path / "builds.yaml"
    builds.save(path, {"mc": b})
    assert builds.load(path)["mc"] == b
    assert buildhistory.start(tmp_path, "mc", "job1", "develop", first=7) == f"{__import__('datetime').date.today().year}.1.7"
